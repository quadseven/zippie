package zippie

import "testing"

// Spray keeps fractional credit per leg. A leg moved to weight 0 while it still
// holds credit must not spend it: the hold is immediate, as in Python, where
// only carrying legs are looked at (#92).
func TestAHeldLegDoesNotSpendLeftoverSprayCredit(t *testing.T) {
	t.Parallel()
	s := NewScheduler()
	s.AddPath(PathState{PathID: 0, Weight: 3, Healthy: true})
	s.AddPath(PathState{PathID: 1, Weight: 2, Healthy: true})
	s.Select(ModeSpray) // leg 0 goes first and leaves leg 1 holding 0.4
	s.SetWeight(1, 0)
	for i := 0; i < 20; i++ {
		if ids := s.Select(ModeSpray); len(ids) != 1 || ids[0] != 0 {
			t.Fatalf("packet %d went to %v after leg 1 was held", i, ids)
		}
	}
}

// Parity is bond traffic like any other copy, so it follows the same rule.
func TestParityStaysOffAHeldLeg(t *testing.T) {
	t.Parallel()
	tr := newTestTransport(t)
	tr.fecEnc = NewFECEncoder(2)
	specs := []LinkSpec{specFor(t, 0, "ethernet", 100), specFor(t, 1, "hotspot", 0)}
	if _, err := tr.SyncLinks(specs); err != nil {
		t.Fatal(err)
	}
	tr.sendParity(0, []byte("a"), []uint8{0})
	tr.sendParity(1, []byte("b"), []uint8{0})
	// The parity frame is the only frame sent, and its header names its leg.
	if tr.fecParitySent.Load() != 1 {
		t.Fatalf("parity frames sent = %d, want 1", tr.fecParitySent.Load())
	}
	f, err := Unpack(tr.fecWire)
	if err != nil {
		t.Fatal(err)
	}
	if f.PathID != 0 {
		t.Fatalf("parity went out on held leg %d", f.PathID)
	}
}
