package zippie

import (
	"bufio"
	"encoding/json"
	"net"
	"path/filepath"
	"strings"
	"sync/atomic"
	"testing"
	"time"
)

func TestANewcomerThatDiesIsEndedAndTheOldVersionCarries(t *testing.T) {
	ended(t, trialFromPackets(t, "die"), "died")
}

func TestANewcomerThatHangsIsEnded(t *testing.T) {
	ended(t, trialFromPackets(t, "hang"), "hung")
}

func TestANewcomerThatLosesAFifthIsEnded(t *testing.T) {
	ended(t, trialFromPackets(t, "drop"), "lost a fifth")
}

func TestANewcomerThatAdds300MillisecondsIsEnded(t *testing.T) {
	ended(t, trialFromPackets(t, "delay"), "added 300 milliseconds")
}

func TestANewcomerWhoseHomeEndIsGoneIsEnded(t *testing.T) {
	ended(t, trialFromPackets(t, "nohome"), "home end is gone")
}

func ended(t *testing.T, note TrialNote, reason string) {
	t.Helper()
	if note.Verdict != VerdictFail || note.Reason != reason || note.Service != "old" || note.ElapsedMS <= 0 {
		t.Fatalf("note %+v", note)
	}
}

func TestADeadNewcomerAtFullShareInterruptsForLessThanTwoSeconds(t *testing.T) {
	gap := fullShareGap(t)
	if gap >= 2*time.Second {
		t.Fatalf("gap %s", gap)
	}
	lim := shortLimits()
	tr := NewTrial(time.Now(), lim)
	tr.stage = "carry"
	old, neu := healthy(40)
	if tr.Step(tr.now, old, neu).Share != 100 {
		t.Fatal("full share was not 100")
	}
	neu.Alive = false
	tr.SetGap(gap)
	d := tr.Step(tr.now.Add(gap), old, neu)
	if !d.EndNew || d.Note.Service != "old" || d.Note.GapMS != gap.Milliseconds() {
		t.Fatalf("decision %+v", d.Note)
	}
}

func TestAGoodNewcomerPassesAndTheOldVersionEndsOnlyAfterTenMinutes(t *testing.T) {
	lim := DefaultTrialLimits()
	lim.StartGrace = 0
	t0 := time.Unix(0, 0)
	tr := NewTrial(t0, lim)
	stepBoth(tr, t0, 0)
	stepBoth(tr, t0.Add(lim.Probe), 30)
	stepBoth(tr, t0.Add(lim.Probe+lim.Tenth), 60)
	carryStart := t0.Add(lim.Probe + lim.Tenth + lim.Turn)
	stepBoth(tr, carryStart, 90)
	early := stepBoth(tr, carryStart.Add(10*time.Minute-time.Millisecond), 120)
	if early.EndOld || early.Note.Service != "old" {
		t.Fatalf("old ended at %s", early.Note.Reason)
	}
	passed := stepBoth(tr, carryStart.Add(10*time.Minute), 150)
	if !passed.EndOld || passed.EndNew || passed.Note.Service != "new" || passed.Note.Verdict != VerdictPass {
		t.Fatalf("pass %+v", passed.Note)
	}
}

func TestBothVersionsSilentPauseTheClock(t *testing.T) {
	lim := DefaultTrialLimits()
	lim.NoVerdict = 15 * time.Minute
	t0 := time.Unix(0, 0)
	tr := NewTrial(t0, lim)
	quiet := EngineSample{Alive: true, Sent: 3, Recv: 3}
	tr.Step(t0, quiet, quiet)
	d := tr.Step(t0.Add(15*time.Minute), quiet, quiet)
	if d.EndNew || d.Note.Verdict != VerdictInProgress {
		t.Fatalf("note %+v", d.Note)
	}
	if d.Note.PausedMS != (15*time.Minute).Milliseconds() || d.Note.ElapsedMS != 0 {
		t.Fatalf("clock ran: %+v", d.Note)
	}
}

// The rows are the real trial, one sample every 100 ms, both engines at a
// 20 ms delay and probe loss zero. Sent minus received is the shape of the
// traffic, so an upload, a download, and an even pair all pass.
func TestRealLimitsJudgeAMatchingShapeAsHealthy(t *testing.T) {
	for _, ratio := range []string{"even", "upload", "download"} {
		t.Run(ratio, func(t *testing.T) {
			tr := NewTrial(time.Unix(0, 0), DefaultTrialLimits())
			d, when := runReal(tr, 700*time.Second, func(now time.Time) (EngineSample, EngineSample) {
				return bothAt(shaped(packets(now), ratio))
			})
			passedAtCarry(t, d, when)
		})
	}
}

func TestThreeSecondsOfSilenceAtFullSharePausesWhenNothingProbes(t *testing.T) {
	tr := NewTrial(time.Unix(0, 0), DefaultTrialLimits())
	freeze := epoch(100*time.Second + 100*time.Millisecond)
	d, when := runReal(tr, 103*time.Second, func(now time.Time) (EngineSample, EngineSample) {
		if now.Before(freeze) {
			n := packets(now)
			return splitAt(n, n, n, n)
		}
		n := packets(epoch(100 * time.Second))
		return splitAt(n, n, n, n)
	})
	if d.Note.Verdict != VerdictInProgress || d.EndNew || d.EndOld || d.Share != 100 {
		t.Fatalf("at %s note %+v share %d", when.Sub(time.Unix(0, 0)), d.Note, d.Share)
	}
	if d.Note.PausedMS < 3000 {
		t.Fatalf("paused %d ms", d.Note.PausedMS)
	}
}

func TestThreeSecondsOfSilenceWithOneProbeASecondStillPasses(t *testing.T) {
	tr := NewTrial(time.Unix(0, 0), DefaultTrialLimits())
	d, when := runReal(tr, 710*time.Second, func(now time.Time) (EngineSample, EngineSample) {
		n := packets(now)
		tick := uint64(now.Sub(time.Unix(0, 0)) / time.Second)
		if !now.Before(epoch(200*time.Second)) && now.Before(epoch(203*time.Second)) {
			n = packets(epoch(200 * time.Second))
		}
		return splitAt(n+tick, n+tick, n+tick, n+tick)
	})
	if when.Sub(time.Unix(0, 0)) < 700*time.Second || d.Note.Verdict != VerdictPass || d.Note.Service != "new" || !d.EndOld || d.EndNew {
		t.Fatalf("when %s note %+v endNew %v endOld %v", when.Sub(time.Unix(0, 0)), d.Note, d.EndNew, d.EndOld)
	}
}

func TestAHealthyUploadPassesWhenTheOldEngineIsFrozenAtFullShare(t *testing.T) {
	for _, probes := range []bool{false, true} {
		t.Run(map[bool]string{false: "quiet", true: "probes"}[probes], func(t *testing.T) {
			tr := NewTrial(time.Unix(0, 0), DefaultTrialLimits())
			d, when := runReal(tr, 700*time.Second, func(now time.Time) (EngineSample, EngineSample) {
				return uploadFrozen(now, probes)
			})
			passedAtCarry(t, d, when)
		})
	}
}

func TestADownloadThatLosesFortyPercentOfItsProbesIsEnded(t *testing.T) {
	tr := NewTrial(time.Unix(0, 0), DefaultTrialLimits())
	d, when := runReal(tr, 30*time.Second, func(now time.Time) (EngineSample, EngineSample) {
		n := packets(now)
		sent, recv := shaped(n, "download")
		old, neu := splitAt(sent, recv, sent, recv)
		neu.Loss = 0.4
		return old, neu
	})
	endedWithin(t, d, when, 5*time.Second, "lost a fifth")
}

func TestFortyPercentProbeLossEndsAQuietHouseAtFullShare(t *testing.T) {
	tr := NewTrial(time.Unix(0, 0), DefaultTrialLimits())
	freeze := epoch(100*time.Second + 100*time.Millisecond)
	d, when := runReal(tr, 120*time.Second, func(now time.Time) (EngineSample, EngineSample) {
		n := packets(now)
		if !now.Before(freeze) {
			n = packets(epoch(100 * time.Second))
		}
		old, neu := splitAt(n, n, n, n)
		if !now.Before(freeze) {
			neu.Loss = 0.4
		}
		return old, neu
	})
	endedWithin(t, d, when, 100*time.Second+100*time.Millisecond, "lost a fifth")
}

func TestAWeakLegOnBothEnginesStillPasses(t *testing.T) {
	tr := NewTrial(time.Unix(0, 0), DefaultTrialLimits())
	d, when := runReal(tr, 700*time.Second, func(now time.Time) (EngineSample, EngineSample) {
		n := packets(now)
		old, neu := splitAt(n, n, n, n)
		old.Legs = []LegSample{countedLeg("2", 0.30)}
		neu.Legs = []LegSample{countedLeg("2", 0.30)}
		return old, neu
	})
	passedAtCarry(t, d, when)
}

func TestOneLostProbeAmongTheFirstFewStillPasses(t *testing.T) {
	tr := NewTrial(time.Unix(0, 0), DefaultTrialLimits())
	d, when := runReal(tr, 700*time.Second, func(now time.Time) (EngineSample, EngineSample) {
		n := packets(now)
		old, neu := splitAt(n, n, n, n)
		old.Legs = []LegSample{countedLeg("1", 0)}
		if now.Before(epoch(6 * time.Second)) {
			neu.Legs = []LegSample{{
				Path: "1", RTT: 20 * time.Millisecond, RTTKnown: true,
				Loss: 0.25, LossKnown: true, Linked: true,
				Resolution: 25, ResolutionKnown: true,
			}}
		} else {
			neu.Legs = []LegSample{countedLeg("1", 0)}
		}
		return old, neu
	})
	passedAtCarry(t, d, when)
}

func TestALegTakenOffAtFullLossDoesNotEndTheNewcomer(t *testing.T) {
	tr := NewTrial(time.Unix(0, 0), DefaultTrialLimits())
	d, when := runReal(tr, 700*time.Second, func(now time.Time) (EngineSample, EngineSample) {
		n := packets(now)
		old, neu := splitAt(n, n, n, n)
		old.Legs = []LegSample{countedLeg("1", 0)}
		neu.Legs = []LegSample{
			countedLeg("1", 0),
			{
				Path: "9", RTT: 20 * time.Millisecond, RTTKnown: true,
				Loss: 1, LossKnown: true, Linked: false,
				Resolution: 5, ResolutionKnown: true,
			},
		}
		return old, neu
	})
	passedAtCarry(t, d, when)
}

func TestAPathTheOldEngineDoesNotKnowUsesTheNewcomersOwnLoss(t *testing.T) {
	tr := NewTrial(time.Unix(0, 0), DefaultTrialLimits())
	d, when := runReal(tr, 30*time.Second, func(now time.Time) (EngineSample, EngineSample) {
		n := packets(now)
		old, neu := splitAt(n, n, n, n)
		old.Legs = []LegSample{countedLeg("1", 0)}
		neu.Legs = []LegSample{countedLeg("2", 0.40)}
		return old, neu
	})
	endedWithin(t, d, when, 5*time.Second, "lost a fifth")
}

func TestTheSamePathAddedThreeHundredMillisecondsIsEnded(t *testing.T) {
	tr := NewTrial(time.Unix(0, 0), DefaultTrialLimits())
	d, when := runReal(tr, 30*time.Second, func(now time.Time) (EngineSample, EngineSample) {
		n := packets(now)
		old, neu := splitAt(n, n, n, n)
		old.Legs = []LegSample{{Path: "1", RTT: 20 * time.Millisecond, RTTKnown: true, Linked: true}}
		neu.Legs = []LegSample{{Path: "1", RTT: 320 * time.Millisecond, RTTKnown: true, Linked: true}}
		return old, neu
	})
	endedWithin(t, d, when, 5*time.Second, "added 300 milliseconds")
}

func TestADifferentPathIsNotCountedAsAddedDelay(t *testing.T) {
	tr := NewTrial(time.Unix(0, 0), DefaultTrialLimits())
	d, when := runReal(tr, 30*time.Second, func(now time.Time) (EngineSample, EngineSample) {
		n := packets(now)
		old, neu := splitAt(n, n, n, n)
		old.RTT = 20 * time.Millisecond
		neu.RTT = 400 * time.Millisecond
		old.Legs = []LegSample{{Path: "1", RTT: 20 * time.Millisecond, RTTKnown: true, Linked: true}}
		neu.Legs = []LegSample{{Path: "2", RTT: 400 * time.Millisecond, RTTKnown: true, Linked: true}}
		return old, neu
	})
	if d.Note.Verdict != VerdictInProgress || d.Note.Reason == "added 300 milliseconds" {
		t.Fatalf("at %s note %+v", when.Sub(time.Unix(0, 0)), d.Note)
	}
}

func TestAHangEndsWithinTwoSecondsWhenTheOldEngineKeepsOnePacketASecond(t *testing.T) {
	// During the turn the share is 50, so the old engine is the only sign
	// that packets are moving. A keepalive once a second must not stretch
	// the two second hang out to twenty.
	fault := 92 * time.Second
	tr := NewTrial(time.Unix(0, 0), DefaultTrialLimits())
	d, when := runReal(tr, fault+3*time.Second, keepaliveAfter(fault))
	endedWithin(t, d, when, fault, "hung")
	if d.Note.Stages[len(d.Note.Stages)-1].Share == 100 {
		t.Fatalf("hang was judged at full share: %+v", d.Note.Stages)
	}
}

func TestTheSameKeepaliveAtFullShareAlsoEndsWithinTwoSeconds(t *testing.T) {
	fault := 200 * time.Second
	tr := NewTrial(time.Unix(0, 0), DefaultTrialLimits())
	d, when := runReal(tr, fault+3*time.Second, keepaliveAfter(fault))
	endedWithin(t, d, when, fault, "hung")
}

func TestAHomeEndThatStopsEndsWithinTwoSeconds(t *testing.T) {
	for _, fault := range []time.Duration{200 * time.Second, 600 * time.Second} {
		t.Run(fault.String(), func(t *testing.T) {
			tr := NewTrial(time.Unix(0, 0), DefaultTrialLimits())
			d, when := runReal(tr, 710*time.Second, homeGoneAfter(fault))
			endedWithin(t, d, when, fault, "home end is gone")
		})
	}
}

func TestFifteenMinutesWithoutAVerdictEndsInTheOldVersion(t *testing.T) {
	lim := DefaultTrialLimits()
	lim.StartGrace = 0
	lim.Probe = time.Hour
	lim.NoVerdict = 15 * time.Minute
	t0 := time.Unix(0, 0)
	tr := NewTrial(t0, lim)
	stepMoving(tr, t0, 0)
	d := stepMoving(tr, t0.Add(15*time.Minute), 1)
	if d.Note.Verdict != VerdictOld || !d.EndNew || d.Note.Service != "old" {
		t.Fatalf("note %+v", d.Note)
	}
}

func TestARestartInTheMiddleStartsTheOldVersion(t *testing.T) {
	path := filepath.Join(t.TempDir(), "trial.json")
	open := TrialNote{Verdict: VerdictInProgress, Service: "old"}
	if err := WriteNote(path, open); err != nil {
		t.Fatal(err)
	}
	note, err := ReadNote(path)
	if err != nil {
		t.Fatal(err)
	}
	if ServiceAfterRestart(note) != "old" {
		t.Fatalf("service %s", ServiceAfterRestart(note))
	}
	done := TrialNote{Verdict: VerdictPass, Service: "new"}
	if ServiceAfterRestart(done) != "new" {
		t.Fatal("a finished pass lost the newcomer")
	}
}

func TestTheRecordNamesEveryMeasuredValueAndSaysWhenThroughputWasNotJudged(t *testing.T) {
	lim := shortLimits()
	lim.Probe = time.Second
	lim.NoVerdict = time.Hour
	t0 := time.Unix(0, 0)
	tr := NewTrial(t0, lim)
	old, neu := healthy(0)
	tr.Step(t0, old, neu)
	old, neu = healthy(25)
	d := tr.Step(t0.Add(lim.Probe), old, neu)
	if d.Note.Verdict != VerdictInProgress {
		t.Fatalf("verdict %s", d.Note.Verdict)
	}
	if len(d.Note.Stages) == 0 {
		t.Fatal("no stage")
	}
	stage := d.Note.Stages[0]
	if stage.Throughput != throughputNotJudged {
		t.Fatalf("throughput %q", stage.Throughput)
	}
	if stage.OldSent != 25 || stage.NewSent != 25 || stage.OldRecv != 25 || stage.NewRecv != 25 {
		t.Fatalf("counters %+v", stage)
	}
	if !stage.LossKnown || stage.Loss != 0 || !stage.DelayKnown || stage.ExtraDelayMS != 0 {
		t.Fatalf("measures %+v", stage)
	}
	if stage.Name != "probe" || stage.Share != 0 || stage.ElapsedMS <= 0 || stage.GapMS != 0 {
		t.Fatalf("stage %+v", stage)
	}
	path := filepath.Join(t.TempDir(), "trial.json")
	if err := WriteNote(path, d.Note); err != nil {
		t.Fatal(err)
	}
	back, err := ReadNote(path)
	if err != nil {
		t.Fatal(err)
	}
	if len(back.Stages) != 1 || back.Stages[0] != stage || back.PausedMS != d.Note.PausedMS {
		t.Fatalf("record %+v", back)
	}
}

func TestShareUsesTheControlSocket(t *testing.T) {
	got := make(chan []byte, 1)
	path := filepath.Join(t.TempDir(), "c.sock")
	ln, err := net.Listen("unix", path)
	if err != nil {
		t.Fatal(err)
	}
	defer ln.Close()
	go answerShare(ln, got)
	if err := SetShare(path, 10); err != nil {
		t.Fatal(err)
	}
	var req judgeRequest
	if err := json.Unmarshal(<-got, &req); err != nil {
		t.Fatal(err)
	}
	if req.Cmd != "share" || req.Percent == nil || *req.Percent != 10 {
		t.Fatalf("request %+v", req)
	}
}

func TestSampleFromControlReadsLossOnEveryPath(t *testing.T) {
	path := filepath.Join(t.TempDir(), "c.sock")
	ln, err := net.Listen("unix", path)
	if err != nil {
		t.Fatal(err)
	}
	defer ln.Close()
	go func() {
		conn, err := ln.Accept()
		if err != nil {
			return
		}
		defer conn.Close()
		_, _ = bufio.NewReader(conn).ReadBytes('\n')
		_ = json.NewEncoder(conn).Encode(map[string]any{
			"ok":   true,
			"sent": 1,
			"recv": 1,
			"stats": map[string]any{
				"transport": map[string]any{"sent": 8, "received": 9},
			},
			"legs": map[string]any{
				"1": map[string]any{"rtt_ms": 20},
				"2": map[string]any{"rtt_ms": 400, "loss_pct": 40, "loss_resolution_pct": 5, "linked": true},
				"3": map[string]any{"loss_pct": 100, "loss_resolution_pct": 5, "linked": false},
				"4": map[string]any{"loss_pct": 25, "loss_resolution_pct": 25, "linked": true},
			},
		})
	}()
	sample, err := SampleFromControl(path, time.Unix(0, 0), true)
	if err != nil {
		t.Fatal(err)
	}
	if sample.Sent != 8 || sample.Recv != 9 || sample.RTTKnown {
		t.Fatalf("sample %+v", sample)
	}
	if !sample.LossKnown || sample.Loss != 0.4 {
		t.Fatalf("loss %v known %v", sample.Loss, sample.LossKnown)
	}
	got := map[string]LegSample{}
	for _, leg := range sample.Legs {
		got[leg.Path] = leg
	}
	wifi, cell := got["1"], got["2"]
	if !wifi.RTTKnown || wifi.RTT != 20*time.Millisecond || wifi.LossKnown {
		t.Fatalf("path 1 %+v", wifi)
	}
	if !cell.RTTKnown || cell.RTT != 400*time.Millisecond || !cell.LossKnown || cell.Loss != 0.4 || !cell.Linked || !cell.ResolutionKnown || cell.Resolution != 5 {
		t.Fatalf("path 2 %+v", cell)
	}
	off, coarse := got["3"], got["4"]
	if off.Linked || !off.LossKnown || off.Loss != 1 || !off.ResolutionKnown || off.Resolution != 5 {
		t.Fatalf("taken off %+v", off)
	}
	if !coarse.Linked || !coarse.LossKnown || coarse.Loss != 0.25 || !coarse.ResolutionKnown || coarse.Resolution != 25 {
		t.Fatalf("coarse %+v", coarse)
	}
}

func answerShare(ln net.Listener, got chan []byte) {
	conn, err := ln.Accept()
	if err != nil {
		return
	}
	defer conn.Close()
	line, _ := bufio.NewReader(conn).ReadBytes('\n')
	got <- line
	_ = json.NewEncoder(conn).Encode(controlReply{OK: true})
}

func trialFromPackets(t *testing.T, mode string) TrialNote {
	t.Helper()
	old, neu, elapsed := packetSamples(t, mode)
	lim := shortLimits()
	t0 := time.Unix(0, 0)
	tr := NewTrial(t0, lim)
	tr.Step(t0, baseline(old), baseline(neu))
	d := tr.Step(t0.Add(elapsed), old, neu)
	if d.Note.Verdict != VerdictInProgress {
		return d.Note
	}
	if mode == "hang" {
		old.Sent++
	}
	if mode == "nohome" {
		old.Recv++
		neu.Sent++
	}
	return tr.Step(t0.Add(elapsed+lim.Hang), old, neu).Note
}

func baseline(_ EngineSample) EngineSample {
	return EngineSample{Alive: true}
}

func packetSamples(t *testing.T, mode string) (EngineSample, EngineSample, time.Duration) {
	t.Helper()
	echo := echoServer(t)
	oldEng := startLab(t, echo, "ok")
	newEng := startLab(t, echo, mode)
	n := 20
	if mode == "delay" {
		n = 5
	}
	started := time.Now()
	blast(t, oldEng.conn.LocalAddr().(*net.UDPAddr), n)
	if mode != "die" {
		blast(t, newEng.conn.LocalAddr().(*net.UDPAddr), n)
	}
	if mode == "die" {
		newEng.stop()
	}
	waitLab(t, oldEng, newEng, mode, n)
	elapsed := time.Since(started)
	if elapsed < time.Millisecond {
		elapsed = time.Millisecond
	}
	return oldEng.sample(), newEng.sample(), elapsed
}

func fullShareGap(t *testing.T) time.Duration {
	t.Helper()
	sink, err := net.ListenUDP("udp", &net.UDPAddr{IP: net.IPv4(127, 0, 0, 1)})
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { sink.Close() })
	got := make(chan time.Time, 128)
	go collect(sink, got)
	dst := sink.LocalAddr().(*net.UDPAddr)
	first := startForward(t, dst)
	stop := make(chan struct{})
	go feed(first, stop)
	time.Sleep(40 * time.Millisecond)
	stopped := time.Now()
	close(stop)
	second := startForward(t, dst)
	stopSecond := make(chan struct{})
	t.Cleanup(func() { close(stopSecond) })
	go feed(second, stopSecond)
	deadline := time.After(2 * time.Second)
	for {
		select {
		case at := <-got:
			if at.After(stopped) {
				return at.Sub(stopped)
			}
		case <-deadline:
			t.Fatal("the old engine carried nothing after the newcomer died")
			return 0
		}
	}
}

func startForward(t *testing.T, dst *net.UDPAddr) *net.UDPAddr {
	t.Helper()
	conn, err := net.ListenUDP("udp", &net.UDPAddr{IP: net.IPv4(127, 0, 0, 1)})
	if err != nil {
		t.Fatal(err)
	}
	done := make(chan struct{})
	go func() {
		defer close(done)
		buf := make([]byte, 64)
		out, err := net.DialUDP("udp", nil, dst)
		if err != nil {
			return
		}
		defer out.Close()
		for {
			_ = conn.SetReadDeadline(time.Now().Add(20 * time.Millisecond))
			n, _, err := conn.ReadFromUDP(buf)
			if err != nil {
				if ne, ok := err.(net.Error); ok && ne.Timeout() {
					continue
				}
				return
			}
			_, _ = out.Write(buf[:n])
		}
	}()
	t.Cleanup(func() {
		conn.Close()
		<-done
	})
	return conn.LocalAddr().(*net.UDPAddr)
}

func collect(conn *net.UDPConn, arrivals chan time.Time) {
	buf := make([]byte, 64)
	for {
		if _, _, err := conn.ReadFromUDP(buf); err != nil {
			return
		}
		select {
		case arrivals <- time.Now():
		default:
		}
	}
}

func feed(dst *net.UDPAddr, stop <-chan struct{}) {
	conn, err := net.DialUDP("udp", nil, dst)
	if err != nil {
		return
	}
	defer conn.Close()
	body := []byte("gap")
	tick := time.NewTicker(5 * time.Millisecond)
	defer tick.Stop()
	for {
		select {
		case <-stop:
			return
		case <-tick.C:
			_, _ = conn.Write(body)
		}
	}
}

func stepBoth(tr *Trial, at time.Time, n uint64) Decision {
	old, neu := healthy(n)
	return tr.Step(at, old, neu)
}

func stepMoving(tr *Trial, at time.Time, n uint64) Decision {
	old, neu := moving(n)
	return tr.Step(at, old, neu)
}

func healthy(n uint64) (EngineSample, EngineSample) {
	s := EngineSample{Alive: true, Sent: n, Recv: n, RTT: 20 * time.Millisecond, RTTKnown: true, LossKnown: true}
	return s, s
}

func moving(n uint64) (EngineSample, EngineSample) {
	s := EngineSample{Alive: true, Sent: n, Recv: n}
	return s, s
}

func passedAtCarry(t *testing.T, d Decision, when time.Time) {
	t.Helper()
	want := time.Unix(0, 0).Add(700 * time.Second)
	if !when.Equal(want) || d.Note.Verdict != VerdictPass || d.Note.Service != "new" || !d.EndOld || d.EndNew {
		t.Fatalf("when %s note %+v endNew %v endOld %v", when.Sub(time.Unix(0, 0)), d.Note, d.EndNew, d.EndOld)
	}
}

func endedWithin(t *testing.T, d Decision, when time.Time, fault time.Duration, reason string) {
	t.Helper()
	if d.Note.Verdict != VerdictFail || d.Note.Reason != reason || d.Note.Service != "old" || !d.EndNew || d.EndOld {
		t.Fatalf("at %s note %+v endNew %v endOld %v", when.Sub(time.Unix(0, 0)), d.Note, d.EndNew, d.EndOld)
	}
	if when.Sub(time.Unix(0, 0)) > fault+2*time.Second {
		t.Fatalf("ended %s after the fault", when.Sub(time.Unix(0, 0))-fault)
	}
}

func epoch(d time.Duration) time.Time {
	return time.Unix(0, 0).Add(d)
}

func runReal(tr *Trial, limit time.Duration, sample func(time.Time) (EngineSample, EngineSample)) (Decision, time.Time) {
	t0 := time.Unix(0, 0)
	step := 100 * time.Millisecond
	var d Decision
	var when time.Time
	for now := t0; !now.After(t0.Add(limit)); now = now.Add(step) {
		old, neu := sample(now)
		d = tr.Step(now, old, neu)
		when = now
		if d.Note.Verdict != VerdictInProgress {
			return d, when
		}
	}
	return d, when
}

func packets(now time.Time) uint64 {
	return uint64(now.Sub(time.Unix(0, 0)) / (100 * time.Millisecond))
}

func shaped(n uint64, ratio string) (uint64, uint64) {
	switch ratio {
	case "upload":
		return 2 * n, n
	case "download":
		return n, 2 * n
	default:
		return n, n
	}
}

func bothAt(sent, recv uint64) (EngineSample, EngineSample) {
	return splitAt(sent, recv, sent, recv)
}

func countedLeg(path string, loss float64) LegSample {
	return LegSample{
		Path: path, RTT: 20 * time.Millisecond, RTTKnown: true,
		Loss: loss, LossKnown: true, Linked: true,
		Resolution: 5, ResolutionKnown: true,
	}
}

func splitAt(oldSent, oldRecv, newSent, newRecv uint64) (EngineSample, EngineSample) {
	rtt := 20 * time.Millisecond
	old := EngineSample{Alive: true, Sent: oldSent, Recv: oldRecv, RTT: rtt, RTTKnown: true, LossKnown: true}
	neu := EngineSample{Alive: true, Sent: newSent, Recv: newRecv, RTT: rtt, RTTKnown: true, LossKnown: true}
	return old, neu
}

func uploadFrozen(now time.Time, probes bool) (EngineSample, EngineSample) {
	n := packets(now)
	sent, recv := shaped(n, "upload")
	oldSent, oldRecv := sent, recv
	if !now.Before(epoch(100*time.Second + 100*time.Millisecond)) {
		oldSent, oldRecv = shaped(packets(epoch(100*time.Second)), "upload")
	}
	if probes {
		tick := uint64(now.Sub(time.Unix(0, 0)) / time.Second)
		sent += tick
		oldSent += tick
	}
	return splitAt(oldSent, oldRecv, sent, recv)
}

func keepaliveAfter(fault time.Duration) func(time.Time) (EngineSample, EngineSample) {
	return func(now time.Time) (EngineSample, EngineSample) {
		n := packets(now)
		if now.Before(epoch(fault)) {
			return bothAt(n, n)
		}
		frozen := packets(epoch(fault)) - 1
		extra := uint64(now.Sub(epoch(fault)) / time.Second)
		return splitAt(frozen+1+extra, frozen, frozen, frozen)
	}
}

func homeGoneAfter(fault time.Duration) func(time.Time) (EngineSample, EngineSample) {
	return func(now time.Time) (EngineSample, EngineSample) {
		n := packets(now)
		oldN := n
		if !now.Before(epoch(100 * time.Second)) {
			oldN = packets(epoch(100 * time.Second))
		}
		if now.Before(epoch(fault)) {
			return splitAt(oldN, oldN, n, n)
		}
		stuck := packets(epoch(fault)) - 1
		return splitAt(oldN, oldN, n, stuck)
	}
}

func shortLimits() TrialLimits {
	lim := DefaultTrialLimits()
	lim.StartGrace = 0
	lim.Hang = 20 * time.Millisecond
	lim.Probe = time.Hour
	lim.MinPackets = 5
	return lim
}

type labEngine struct {
	conn  *net.UDPConn
	echo  *net.UDPAddr
	mode  string
	sent  atomic.Uint64
	recv  atomic.Uint64
	rtt   atomic.Int64
	known atomic.Bool
	alive atomic.Bool
}

func startLab(t *testing.T, echo *net.UDPAddr, mode string) *labEngine {
	t.Helper()
	conn, err := net.ListenUDP("udp", &net.UDPAddr{IP: net.IPv4(127, 0, 0, 1)})
	if err != nil {
		t.Fatal(err)
	}
	eng := &labEngine{conn: conn, echo: echo, mode: mode}
	eng.alive.Store(true)
	done := make(chan struct{})
	go func() {
		defer close(done)
		eng.loop()
	}()
	t.Cleanup(func() {
		eng.stop()
		<-done
	})
	return eng
}

func (e *labEngine) stop() {
	if e.alive.CompareAndSwap(true, false) {
		_ = e.conn.Close()
	}
}

func (e *labEngine) sample() EngineSample {
	s := EngineSample{Alive: e.alive.Load(), Sent: e.sent.Load(), Recv: e.recv.Load()}
	if e.known.Load() {
		s.RTT = time.Duration(e.rtt.Load())
		s.RTTKnown = true
	}
	// The lab has no probe window. Dropping one packet in five is the same
	// fifth the engine reports as loss_pct 20.
	if e.mode == "drop" && e.sent.Load() > 0 {
		s.Loss = 0.2
		s.LossKnown = true
	}
	return s
}

func (e *labEngine) loop() {
	buf := make([]byte, 2048)
	reply := make([]byte, 2048)
	client, err := net.DialUDP("udp", nil, e.echo)
	if err != nil {
		return
	}
	defer client.Close()
	for e.alive.Load() {
		_ = e.conn.SetReadDeadline(time.Now().Add(20 * time.Millisecond))
		n, _, err := e.conn.ReadFromUDP(buf)
		if err != nil {
			if ne, ok := err.(net.Error); ok && ne.Timeout() && e.alive.Load() {
				continue
			}
			return
		}
		if !e.alive.Load() {
			return
		}
		if e.mode == "hang" {
			continue
		}
		sent := e.sent.Add(1)
		if e.mode == "drop" && sent%5 == 0 {
			continue
		}
		start := time.Now()
		if e.mode == "delay" {
			time.Sleep(300 * time.Millisecond)
		}
		if e.mode == "nohome" {
			continue
		}
		if _, err := client.Write(buf[:n]); err != nil {
			continue
		}
		_ = client.SetReadDeadline(time.Now().Add(50 * time.Millisecond))
		if _, err := client.Read(reply); err != nil {
			continue
		}
		e.recv.Add(1)
		e.rtt.Store(int64(time.Since(start)))
		e.known.Store(true)
	}
}

func echoServer(t *testing.T) *net.UDPAddr {
	t.Helper()
	conn, err := net.ListenUDP("udp", &net.UDPAddr{IP: net.IPv4(127, 0, 0, 1)})
	if err != nil {
		t.Fatal(err)
	}
	done := make(chan struct{})
	go func() {
		defer close(done)
		buf := make([]byte, 2048)
		for {
			n, addr, err := conn.ReadFromUDP(buf)
			if err != nil {
				return
			}
			_, _ = conn.WriteToUDP(buf[:n], addr)
		}
	}()
	t.Cleanup(func() {
		conn.Close()
		<-done
	})
	return conn.LocalAddr().(*net.UDPAddr)
}

func blast(t *testing.T, dst *net.UDPAddr, n int) {
	t.Helper()
	conn, err := net.DialUDP("udp", nil, dst)
	if err != nil {
		t.Fatal(err)
	}
	defer conn.Close()
	body := []byte("pkt")
	for i := 0; i < n; i++ {
		if _, err := conn.Write(body); err != nil {
			t.Fatal(err)
		}
	}
}

func waitLab(t *testing.T, old, neu *labEngine, mode string, n int) {
	t.Helper()
	deadline := time.Now().Add(4 * time.Second)
	for time.Now().Before(deadline) {
		if labReady(old, neu, mode, n) {
			return
		}
		time.Sleep(5 * time.Millisecond)
	}
	t.Fatalf("packets did not settle: old %+v new %+v", old.sample(), neu.sample())
}

func labReady(old, neu *labEngine, mode string, n int) bool {
	if old.sent.Load() < uint64(n) || old.recv.Load() < uint64(n) {
		return false
	}
	switch mode {
	case "die":
		return !neu.alive.Load()
	case "hang":
		return true
	case "drop":
		return neu.sent.Load() >= uint64(n) && neu.recv.Load()+neu.sent.Load()/5 >= neu.sent.Load()
	case "delay":
		return neu.sent.Load() >= uint64(n) && neu.recv.Load() >= neu.sent.Load() && neu.known.Load()
	case "nohome":
		return neu.sent.Load() >= uint64(n) && neu.recv.Load() == 0
	default:
		return neu.recv.Load() >= uint64(n)
	}
}

func TestANewcomerHasTheSettingsOfTheEngineInService(t *testing.T) {
	// As the agent starts it, go_datapath.py, and each dropped flag in its other form too.
	inService := []string{
		"-role=travel", "-control-socket=/run/old.sock", "-local-port=51830", "-duplicate=true",
		"-exit-when-alone-for=60s", "-exit-on-stdin-close", "-auth=enforce", "-auth-key-file=/etc/key",
		"-auth-peer-id=2", "--join", "even", "-control-socket", "/run/other.sock",
	}
	got := strings.Join(NewcomerArgs(inService, "/run/new.sock", "odd"), " ")
	want := "-role=travel -local-port=51830 -duplicate=true -exit-when-alone-for=60s -auth=enforce -auth-key-file=/etc/key " +
		"-auth-peer-id=2 -join=odd -control-socket=/run/new.sock -exit-on-stdin-close"
	if got != want {
		t.Fatalf("got  %s\nwant %s", got, want)
	}
}

func TestTheNextNewcomerHasTheOtherColour(t *testing.T) {
	for _, c := range []struct {
		inService []string
		want      string
	}{
		{[]string{"-role=travel"}, "odd"}, // one that joined nobody is even
		{[]string{"-join=odd"}, "even"},
		{[]string{"--join", "odd"}, "even"},
		{[]string{"-join=even"}, "odd"},
	} {
		if got := NextColour(c.inService); got != c.want {
			t.Errorf("after %v: %s, want %s", c.inService, got, c.want)
		}
	}
}
