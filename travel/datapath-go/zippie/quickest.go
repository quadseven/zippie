package zippie

import "time"

const (
	// quickestSilent is how far behind the leg heard last a leg may be and still
	// count as answering. Relative, because an idle bond probes less often.
	quickestSilent = 2500 * time.Millisecond
	// quickestLossPct is the probe loss above which a leg is not quick, whatever
	// its answers took: a lost small packet waits for its repair.
	quickestLossPct = 10
	// quickestGain is how much of the current leg's round trip another may take
	// and still not replace it, so that two similar legs do not trade places.
	quickestGain = 0.8
)

// legReading is what the choice of the quickest leg looks at.
type legReading struct {
	id      uint8
	rtt     time.Duration
	heard   time.Time
	lossPct float64
}

// quickestLeg names the leg small packets go on, or false when no leg qualifies.
func quickestLeg(current uint8, has bool, legs []legReading) (uint8, bool) {
	var newest time.Time
	for _, l := range legs {
		if l.heard.After(newest) {
			newest = l.heard
		}
	}
	var best, held *legReading
	for i := range legs {
		l := &legs[i]
		if newest.Sub(l.heard) > quickestSilent || l.lossPct > quickestLossPct {
			continue
		}
		if best == nil || l.rtt < best.rtt {
			best = l
		}
		if has && l.id == current {
			held = l
		}
	}
	if best == nil {
		return 0, false
	}
	if held != nil && float64(best.rtt) > quickestGain*float64(held.rtt) {
		return held.id, true
	}
	return best.id, true
}

// chooseQuickest judges the carrying legs again and tells the scheduler.
func (t *Transport) chooseQuickest() {
	t.linkMu.Lock()
	defer t.linkMu.Unlock()
	var ids [8]uint8
	var room [8]legReading
	legs := room[:0]
	for _, id := range t.scheduler.carryingPaths(ids[:0]) {
		rtt, ok := t.smoothRTT[id]
		if !ok {
			continue
		}
		loss, _, _ := t.recordLocked(id).lossPct()
		legs = append(legs, legReading{id: id, rtt: rtt, heard: t.linkRX[id], lossPct: loss})
	}
	t.scheduler.SetQuickest(quickestLeg(t.scheduler.quickest, t.scheduler.hasQuickest, legs))
}
