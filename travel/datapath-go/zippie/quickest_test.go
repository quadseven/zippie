package zippie

import (
	"slices"
	"testing"
	"time"
)

func threeLegs() *Scheduler {
	s := NewScheduler()
	s.AddPath(PathState{PathID: 1, Weight: 40, Healthy: true})
	s.AddPath(PathState{PathID: 2, Weight: 64, Healthy: true})
	s.AddPath(PathState{PathID: 3, Weight: 80, Healthy: true})
	return s
}

func TestSmallPacketsTakeTheQuickestLeg(t *testing.T) {
	t.Parallel()
	s := threeLegs()
	s.SetQuickest(1, true)
	if got := s.Select(ModeDuplicate); !slices.Equal(got, []uint8{1, 3}) {
		t.Errorf("a duplicate went on %v, want the quickest and the heaviest of the rest", got)
	}
	if got := s.Select(ModeSingle); !slices.Equal(got, []uint8{1}) {
		t.Errorf("a single copy went on %v, want the quickest", got)
	}
}

func TestTheHeaviestLegIsChosenWithoutAQuickestOneThatCarries(t *testing.T) {
	t.Parallel()
	unknown, held := threeLegs(), threeLegs()
	held.AddPath(PathState{PathID: 4, Weight: 8, Healthy: true})
	held.SetQuickest(1, true)
	held.SetWeight(1, 0)
	for name, s := range map[string]*Scheduler{"unknown": unknown, "held at zero": held} {
		if got := s.Select(ModeDuplicate); !slices.Equal(got, []uint8{3, 2}) {
			t.Errorf("%s: a duplicate went on %v, want the two heaviest", name, got)
		}
		if got := s.Select(ModeSingle); !slices.Equal(got, []uint8{3}) {
			t.Errorf("%s: a single copy went on %v, want the heaviest", name, got)
		}
	}
}

func TestWithoutDuplicationASmallPacketIsNotSpread(t *testing.T) {
	t.Parallel()
	c := NewClassifier(ClassifierConfig{DuplicateMaxBytes: 250})
	if small, bulk := c.ModeFor(250, 3, false, true), c.ModeFor(251, 3, false, true); small != ModeSingle || bulk != ModeSpray {
		t.Fatalf("small went %v and bulk %v, want single and spray", small, bulk)
	}
	if got := c.ModeFor(250, 3, false, false); got != ModeSpray {
		t.Fatalf("with no quickest leg known a small packet went %v, want spray", got)
	}
}

func TestQuickestLegIsSteadyAndHeard(t *testing.T) {
	t.Parallel()
	now := time.Unix(1000, 0)
	ms := time.Millisecond
	leg := func(id uint8, rtt time.Duration, ago time.Duration, loss float64) legReading {
		return legReading{id: id, rtt: rtt, heard: now.Add(-ago), lossPct: loss}
	}
	for name, c := range map[string]struct {
		legs []legReading
		want uint8
		ok   bool
	}{
		"nothing known":            {nil, 0, false},
		"clearly quicker":          {[]legReading{leg(1, 79*ms, 0, 0), leg(2, 100*ms, 0, 0)}, 1, true},
		"only a little quicker":    {[]legReading{leg(1, 81*ms, 0, 0), leg(2, 100*ms, 0, 0)}, 2, true},
		"the old one fell silent":  {[]legReading{leg(1, 200*ms, 0, 0), leg(2, 20*ms, 2600*ms, 0)}, 1, true},
		"the old one loses probes": {[]legReading{leg(1, 200*ms, 0, 0), leg(2, 20*ms, 0, 10.1)}, 1, true},
		"every leg is as quiet":    {[]legReading{leg(1, 200*ms, 9*time.Second, 0), leg(2, 20*ms, 9*time.Second, 0)}, 2, true},
		"every leg loses probes":   {[]legReading{leg(1, 200*ms, 0, 30), leg(2, 20*ms, 0, 30)}, 0, false},
	} {
		if got, ok := quickestLeg(2, true, c.legs); got != c.want || ok != c.ok {
			t.Errorf("%s: %d %v, want %d %v", name, got, ok, c.want, c.ok)
		}
	}
}

func TestTheTransportNamesTheQuickestLeg(t *testing.T) {
	t.Parallel()
	tr, err := NewTravel(TravelConfig{Local: freeUDPAddr(t), ReorderDeadline: time.Second})
	if err != nil {
		t.Fatal(err)
	}
	defer tr.Close()
	now := time.Now()
	tr.linkMu.Lock()
	tr.scheduler = threeLegs()
	for id, rtt := range map[uint8]time.Duration{1: 30, 2: 90, 3: 120} {
		tr.linkRX[id] = now
		tr.kaSent[id] = map[uint64]time.Time{7: now.Add(-rtt * time.Millisecond)}
		tr.settleReplyLocked(id, 7, now)
	}
	tr.linkMu.Unlock()
	tr.adapt(now)
	if got := tr.scheduler.Select(ModeSingle); !slices.Equal(got, []uint8{1}) {
		t.Fatalf("small packets go on %v, want the leg that answers in 30 ms", got)
	}
}
