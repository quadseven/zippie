package zippie

import (
	"net"
	"testing"
	"time"
)

// With one leg carrying there is no slower leg to wait for, so a gap is a loss.
// The 2 ms and the three requests below are the values the design fixes: the
// sender answers a sequence at most MaxResendsPerSeq (2) times, and one more
// request covers a request that was lost itself.

func oneLegTracker() (*NackTracker, func(time.Duration)) {
	n, advance := fakeNackTracker(60, 150)
	n.quickDelay = 2 * time.Millisecond
	n.Resolve(1, fastLeg, true)
	advance(legQuiet + time.Millisecond) // the stream is no longer new
	return n, advance
}

func TestANewStreamKeepsTheWait(t *testing.T) {
	t.Parallel()
	n, advance := oneLegTracker()
	n.ResetStream()
	n.Resolve(12, fastLeg, true)
	n.NoteGap([]uint64{11})
	advance(59 * time.Millisecond)
	wantDue(t, n, "a slower leg may not have been heard yet")
	advance(time.Millisecond)
	wantDue(t, n, "after the ordinary wait", 11)
}

func wantDue(t *testing.T, n *NackTracker, why string, want ...uint64) {
	t.Helper()
	got := n.Due(nil)
	if len(got) != len(want) {
		t.Fatalf("%s: Due() = %v, want %v", why, got, want)
	}
	for i := range want {
		if got[i] != want[i] {
			t.Fatalf("%s: Due() = %v, want %v", why, got, want)
		}
	}
}

func TestOneCarryingLegAsksAtOnce(t *testing.T) {
	t.Parallel()
	n, advance := oneLegTracker()
	n.Resolve(12, fastLeg, true)
	n.NoteGap([]uint64{11})
	advance(time.Millisecond)
	wantDue(t, n, "before the quick delay")
	at, ok := n.NextDeadline()
	if !ok || at.Sub(n.now()) != time.Millisecond {
		t.Fatalf("NextDeadline() = %v, %v; the timer must wake in 1 ms", at.Sub(n.now()), ok)
	}
	advance(time.Millisecond)
	wantDue(t, n, "after the quick delay", 11)
}

func TestTwoCarryingLegsKeepTheWait(t *testing.T) {
	t.Parallel()
	n, advance := oneLegTracker()
	n.Resolve(13, fastLeg, true)
	n.Resolve(12, slowLeg, true)
	n.NoteGap([]uint64{11})
	advance(59 * time.Millisecond)
	wantDue(t, n, "two legs carry")
	advance(time.Millisecond)
	wantDue(t, n, "two legs carry, after the ordinary wait", 11)
	advance(time.Second)
	n.Resolve(20, fastLeg, true)
	n.Resolve(21, slowLeg, true)
	wantDue(t, n, "no repeat while two legs carry")
}

func TestAQuietLegStopsCountingAndCountsAgainAtOnce(t *testing.T) {
	t.Parallel()
	n, advance := oneLegTracker()
	n.Resolve(10, slowLeg, true)
	n.Resolve(12, fastLeg, true)
	n.NoteGap([]uint64{11})
	advance(60 * time.Millisecond)
	n.Due(nil) // the first look at both legs starts their clocks
	n.Resolve(11, fastLeg, false)
	advance(legQuiet + time.Millisecond)
	n.Resolve(14, fastLeg, true)
	n.NoteGap([]uint64{13})
	advance(2 * time.Millisecond)
	wantDue(t, n, "the slow leg has been quiet", 13)

	n.Resolve(15, slowLeg, true)
	n.Resolve(17, fastLeg, true)
	n.NoteGap([]uint64{16})
	advance(2 * time.Millisecond)
	wantDue(t, n, "the slow leg carries again")
}

// answer settles one gap after took, so the tracker learns the answer time.
func answer(t *testing.T, n *NackTracker, advance func(time.Duration), seq uint64, took time.Duration) {
	t.Helper()
	n.Resolve(seq+1, fastLeg, true)
	n.NoteGap([]uint64{seq})
	advance(2 * time.Millisecond)
	wantDue(t, n, "first request", seq)
	advance(took)
	n.Resolve(seq, fastLeg, false)
}

func TestAnUnansweredRequestIsRepeatedWithABound(t *testing.T) {
	t.Parallel()
	n, advance := oneLegTracker()
	for i := uint64(0); i < 40; i++ {
		answer(t, n, advance, 100+2*i, 50*time.Millisecond)
	}
	n.Resolve(301, fastLeg, true)
	n.NoteGap([]uint64{300})
	advance(2 * time.Millisecond)
	wantDue(t, n, "first request", 300)
	advance(50 * time.Millisecond)
	wantDue(t, n, "an answer may still be on its way")
	at, ok := n.NextDeadline()
	if !ok {
		t.Fatal("no timer for the repeat: an idle bond would never send it")
	}
	if wait := at.Sub(n.now()); wait <= 0 || wait > 25*time.Millisecond {
		t.Fatalf("the repeat is %v away; answers take 50 ms, so half as long again is too late", wait)
	}
	advance(at.Sub(n.now()))
	wantDue(t, n, "the request or its answer was lost", 300)
	advance(75 * time.Millisecond)
	wantDue(t, n, "the second answer was lost too", 300)
	advance(time.Second)
	wantDue(t, n, "the bound")
	if n.NacksSent != 41 || n.Repeated != 2 {
		t.Fatalf("NacksSent = %d, Repeated = %d; want 41 sequences and 2 repeats", n.NacksSent, n.Repeated)
	}
	if at, ok := n.NextDeadline(); ok {
		t.Fatalf("a timer at %v with nothing left to ask", at)
	}
}

func TestTheRepeatFollowsASlowerAnswer(t *testing.T) {
	t.Parallel()
	n, advance := oneLegTracker()
	for i := uint64(0); i < 40; i++ {
		answer(t, n, advance, 100+2*i, 50*time.Millisecond)
	}
	// The link's queue fills: answers now take 120 ms, so each comes after a
	// repeat, and the tracker has to learn the longer time all the same.
	for seq := uint64(200); seq < 280; seq += 2 {
		n.Resolve(seq+1, fastLeg, true)
		n.NoteGap([]uint64{seq})
		advance(2 * time.Millisecond)
		n.Due(nil)
		for i := 0; i < 120; i++ {
			advance(time.Millisecond)
			n.Due(nil)
		}
		n.Resolve(seq, fastLeg, false)
	}
	before := n.Repeated
	n.Resolve(301, fastLeg, true)
	n.NoteGap([]uint64{300})
	advance(2 * time.Millisecond)
	n.Due(nil)
	for i := 0; i < 119; i++ {
		advance(time.Millisecond)
		n.Due(nil)
	}
	if n.Repeated != before {
		t.Fatal("still repeats before an ordinary answer can arrive: every resend is bought twice")
	}
}

func TestTheStreamMovingOnEndsTheRepeats(t *testing.T) {
	t.Parallel()
	n, advance := oneLegTracker()
	n.Resolve(12, fastLeg, true)
	n.NoteGap([]uint64{11})
	advance(2 * time.Millisecond)
	wantDue(t, n, "first request", 11)
	n.ForgetBefore(13)
	advance(time.Second)
	wantDue(t, n, "the stream moved on")
}

// The rule has to be switched on where the travel router uses it.
func TestTheTransportAsksAtOnceOnOneLeg(t *testing.T) {
	t.Parallel()
	tr, err := New(Config{LocalBind: &net.UDPAddr{IP: net.IPv4(127, 0, 0, 1)}, ReorderDeadline: 250 * time.Millisecond})
	if err != nil {
		t.Fatal(err)
	}
	defer tr.Close()
	if tr.nacks.quickDelay != 2*time.Millisecond {
		t.Fatalf("quickDelay = %v, want 2ms", tr.nacks.quickDelay)
	}
	if _, ok := tr.StatsSnapshot()["nacks"].(map[string]uint64)["repeated"]; !ok {
		t.Fatal("the status document does not count the repeats")
	}
}
