package zippie

import (
	"net"
	"testing"
	"time"
)

// Expected values follow the constants and arithmetic of transport.py
// AdaptiveRecovery (#62): step 50 ms, one evaluation a second, five healthy
// evaluations a step down, ceiling the smaller of four baselines and 1000 ms.

func TestRecoveryWidensOnImpairmentAndRelaxesSlowly(t *testing.T) {
	t.Parallel()
	r, err := newAdaptiveRecovery(250*time.Millisecond, 0)
	if err != nil {
		t.Fatal(err)
	}
	now := time.Unix(1000, 0)
	eval := func(e recoveryEvidence) bool {
		now = now.Add(time.Second)
		return r.adapt(now, e)
	}
	if eval(recoveryEvidence{capped: 9}) {
		t.Fatal("the first evaluation only sets the baseline of the counters")
	}
	if !eval(recoveryEvidence{capped: 10}) || r.deadline != 300*time.Millisecond {
		t.Fatalf("deadline = %v after one capped NACK, want 300ms", r.deadline)
	}
	if r.adapt(now.Add(100*time.Millisecond), recoveryEvidence{capped: 11}) {
		t.Fatal("moved twice inside one second")
	}
	// 0.8 of 300 ms is 240 ms, so 241 ms of round trip is pressure.
	if !eval(recoveryEvidence{capped: 10, worstRTT: 241 * time.Millisecond}) || r.deadline != 350*time.Millisecond {
		t.Fatalf("deadline = %v under round trip pressure, want 350ms", r.deadline)
	}
	for i := 0; i < 4; i++ {
		if eval(recoveryEvidence{capped: 10}) {
			t.Fatalf("relaxed after %d healthy evaluations, want 5", i+1)
		}
	}
	if !eval(recoveryEvidence{capped: 10}) || r.deadline != 300*time.Millisecond {
		t.Fatalf("deadline = %v after five healthy evaluations, want 300ms", r.deadline)
	}
	for i := uint64(0); i < 40; i++ {
		eval(recoveryEvidence{capped: 11 + i})
	}
	if r.deadline != 1000*time.Millisecond {
		t.Fatalf("deadline = %v at the ceiling, want 1s", r.deadline)
	}
}

func TestRecoveryCoversTheSkewAtOnce(t *testing.T) {
	t.Parallel()
	r, err := newAdaptiveRecovery(250*time.Millisecond, 0)
	if err != nil {
		t.Fatal(err)
	}
	now := time.Unix(1000, 0)
	// (60 + 20) / 0.6 = 133.3, under the baseline.
	if r.adapt(now, recoveryEvidence{skew: 60 * time.Millisecond, haveSkew: true}) {
		t.Fatal("60 ms of skew moved a 250 ms deadline")
	}
	// (200 + 20) / 0.6 = 366.7, rounded up to 367.
	if !r.adapt(now, recoveryEvidence{skew: 200 * time.Millisecond, haveSkew: true}) || r.deadline != 367*time.Millisecond {
		t.Fatalf("deadline = %v for 200 ms of skew, want 367ms", r.deadline)
	}
	for i := 0; i < 30; i++ {
		now = now.Add(time.Second)
		r.adapt(now, recoveryEvidence{skew: 200 * time.Millisecond, haveSkew: true})
	}
	if r.deadline != 367*time.Millisecond {
		t.Fatalf("deadline = %v, want it held at the skew floor of 367ms", r.deadline)
	}
}

// recoverySecond judges once a second, as the transport does.
func recoverySecond(t *testing.T) (*adaptiveRecovery, func(recoveryEvidence)) {
	t.Helper()
	r, err := newAdaptiveRecovery(250*time.Millisecond, 0)
	if err != nil {
		t.Fatal(err)
	}
	now := time.Unix(1000, 0)
	return r, func(e recoveryEvidence) {
		now = now.Add(time.Second)
		r.adapt(now, e)
	}
}

// Seen on a router after a restart on 2026-12-26: 950 ms, and 70 seconds of
// 50 ms steps back to 250. (550 + 20) / 0.6 = 950.
func TestOneSlowReadingIsForgottenAfterFiveSeconds(t *testing.T) {
	t.Parallel()
	r, second := recoverySecond(t)
	slow := recoveryEvidence{skew: 550 * time.Millisecond, haveSkew: true}
	settled := recoveryEvidence{skew: 40 * time.Millisecond, haveSkew: true}
	second(slow)
	second(slow)
	if r.deadline != 950*time.Millisecond {
		t.Fatalf("deadline = %v for 550 ms of skew, want 950ms", r.deadline)
	}
	for i := 0; i < 4; i++ {
		second(settled)
	}
	if r.deadline != 950*time.Millisecond {
		t.Fatalf("deadline = %v after four seconds, want it held for five", r.deadline)
	}
	second(settled)
	if r.deadline != 250*time.Millisecond {
		t.Fatalf("deadline = %v after five seconds without the skew, want 250ms", r.deadline)
	}
}

// Readings that swing must not open and close the window: the widest one of
// the last five seconds holds. (200 + 20) / 0.6 = 367 rounded up.
func TestASkewThatComesAndGoesIsHeld(t *testing.T) {
	t.Parallel()
	r, second := recoverySecond(t)
	for i := 0; i < 40; i++ {
		skew := 40 * time.Millisecond
		if i%4 == 0 {
			skew = 200 * time.Millisecond
		}
		second(recoveryEvidence{skew: skew, haveSkew: true})
		if r.deadline != 367*time.Millisecond {
			t.Fatalf("deadline = %v in second %d, want 367ms throughout", r.deadline, i)
		}
	}
}

// What loss earned stays when the skew lapses, and still falls in slow steps.
func TestLossKeepsItsOwnWideningWhenTheSkewLapses(t *testing.T) {
	t.Parallel()
	r, second := recoverySecond(t)
	second(recoveryEvidence{}) // sets the baseline of the counters
	second(recoveryEvidence{skew: 200 * time.Millisecond, haveSkew: true})
	second(recoveryEvidence{skew: 200 * time.Millisecond, haveSkew: true, abandoned: 1})
	if r.deadline != 417*time.Millisecond {
		t.Fatalf("deadline = %v, want 367ms of skew and one step of 50ms", r.deadline)
	}
	second(recoveryEvidence{abandoned: 2})
	for i := 0; i < 4; i++ {
		second(recoveryEvidence{abandoned: 2})
	}
	if r.deadline != 350*time.Millisecond {
		t.Fatalf("deadline = %v, want 250ms and the two steps that loss earned", r.deadline)
	}
	for i := 0; i < 10; i++ {
		second(recoveryEvidence{abandoned: 2})
	}
	if r.deadline != 250*time.Millisecond {
		t.Fatalf("deadline = %v after ten more healthy seconds, want 250ms", r.deadline)
	}
}

func TestRecoveryRefusesACeilingAtOrBelowTheBaseline(t *testing.T) {
	t.Parallel()
	for _, ceiling := range []time.Duration{250 * time.Millisecond, 100 * time.Millisecond} {
		if _, err := newAdaptiveRecovery(250*time.Millisecond, ceiling); err == nil {
			t.Errorf("a ceiling of %v over a 250ms baseline was accepted", ceiling)
		}
	}
}

// Home reports each path's downstream round trip on its own probes, and the
// spread between them is what the travel end has to wait out.
func TestHomeProbesWidenTheDeadlineThroughTheTransport(t *testing.T) {
	t.Parallel()
	tr, err := New(Config{
		LocalBind: &net.UDPAddr{IP: net.IPv4(127, 0, 0, 1)}, ReorderDeadline: 250 * time.Millisecond,
		Epoch: 7, AdaptiveRecovery: true,
	})
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(tr.Close)
	for id, ms := range map[uint8]byte{0: 20, 1: 220} {
		tr.notePeerRTT(Frame{PathID: id, Flags: FlagKeepalive, Payload: []byte{0, ms}})
	}
	tr.adapt(time.Now())
	tr.rxMu.Lock()
	deadline, ceiling := tr.reassembler.reorderDeadline, tr.nacks.maxDelay
	tr.rxMu.Unlock()
	// 200 ms of spread gives 367 ms as above; the NACK ceiling is 0.6 of it.
	if deadline != 367*time.Millisecond || ceiling.Round(time.Millisecond) != 220*time.Millisecond {
		t.Fatalf("deadline %v and NACK ceiling %v, want 367ms and 220ms", deadline, ceiling)
	}
	if got := tr.StatsSnapshot()["recovery"].(map[string]uint64)["reorder_deadline_ms"]; got != 367 {
		t.Fatalf("reported deadline = %d, want 367", got)
	}
}

// datapath.py update_duplicate_loss: three samples with EVERY carrying leg over
// the threshold widen, three with ANY leg under half of it narrow again.
func TestDuplicatesWidenOnCorrelatedLossOnly(t *testing.T) {
	t.Parallel()
	s := NewScheduler()
	for id := uint8(0); id < 3; id++ {
		s.AddPath(PathState{PathID: id, Weight: 10, Healthy: true})
	}
	copies := func() int { return len(s.Select(ModeDuplicate)) }
	sample := func(n int, losses ...float64) {
		for ; n > 0; n-- {
			s.UpdateDuplicateLoss(10, func(id uint8) (float64, bool) {
				if int(id) >= len(losses) {
					return 0, false
				}
				return losses[id], true
			})
		}
	}
	sample(9, 90, 90, 0)
	if copies() != 2 {
		t.Fatal("two bad legs beside a clean one widened the fan-out")
	}
	sample(9, 20, 20)
	if copies() != 2 {
		t.Fatal("an unmeasured leg widened the fan-out")
	}
	sample(2, 20, 20, 20)
	if copies() != 2 {
		t.Fatal("widened after two samples, want three")
	}
	sample(1, 20, 20, 20)
	if copies() != 3 {
		t.Fatal("loss on every leg did not widen the fan-out")
	}
	sample(3, 20, 20, 5)
	if copies() != 3 {
		t.Fatal("narrowed at exactly half the threshold, want below it")
	}
	sample(3, 20, 20, 4)
	if copies() != 2 {
		t.Fatal("did not narrow once a leg recovered")
	}
	sample(3, 20, 20, 20)
	s.SetWeight(2, 0)
	s.SetWeight(2, 10)
	if copies() != 2 {
		t.Fatal("a leg held out and back kept the widening it had not earned")
	}
}

func TestDuplicateFanoutFollowsTheConfigAndNeverDropsBelowTwo(t *testing.T) {
	t.Parallel()
	for configured, want := range map[int]int{0: 2, 1: 2, 2: 2, 3: 3, 9: 4} {
		s := NewScheduler()
		s.SetDuplicateFanout(configured)
		for id := uint8(0); id < 4; id++ {
			s.AddPath(PathState{PathID: id, Weight: 10, Healthy: true})
		}
		if got := len(s.Select(ModeDuplicate)); got != want {
			t.Errorf("fan-out %d put a duplicate on %d of 4 legs, want %d", configured, got, want)
		}
	}
}
