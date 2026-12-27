package zippie

import (
	"fmt"
	"log"
	"math"
	"time"
)

// Adaptive recovery (#62), as in travel/bond-agent/zippie/transport.py: ONE
// moving number, the reorder deadline, with the NACK ceiling derived from it.
// The retransmit ring needs no such change here, because it already holds
// packets for longer than the widest deadline (DefaultRetransmitTTL).
const (
	adaptInterval     = time.Second
	adaptStep         = 50 * time.Millisecond
	adaptHealthyEvals = 5
	// A round trip above this share of the deadline is pressure before
	// anything has been lost.
	adaptRTTHeadroom   = 0.8
	adaptMaxMultiplier = 4
	adaptHardCeiling   = time.Second
	// skewMargin is added to the spread between legs before it sets a floor.
	skewMargin = 20 * time.Millisecond
	// skewHold is how long the widest spread still counts after it was last
	// seen. Home probes every two seconds, so it spans two fresh readings.
	skewHold = 5 * time.Second

	duplicateLossInterval = 2 * time.Second
)

// recoveryEvidence is what one evaluation judges.
type recoveryEvidence struct {
	// late counts the packets, resent ones too, that arrived after their gap was
	// given up. It is cumulative. Gaps given up and capped NACKs are left out:
	// they also climb when a packet is lost for good, and no wait brings that
	// one back.
	late     uint64
	worstRTT time.Duration
	skew     time.Duration
	haveSkew bool
}

type adaptiveRecovery struct {
	baseline, deadline, ceiling time.Duration

	// The deadline is skewFloor plus what late packets and round trips have earned on
	// top of it. skewFloor is a measurement and ends skewHold after it was last
	// seen; the rest falls in slow steps. nextFloor is the widest floor since.
	skewFloor, nextFloor time.Duration
	skewSeen             time.Time

	evaluated    time.Time
	lastLate     uint64
	healthyEvals int

	increases, decreases uint64
}

// newAdaptiveRecovery takes a ceiling of zero as "derive one", which for a
// baseline at the hard ceiling leaves the deadline fixed. A configured ceiling
// with no room to widen is refused: it would be adaptation in name only.
func newAdaptiveRecovery(baseline, ceiling time.Duration) (*adaptiveRecovery, error) {
	if ceiling == 0 {
		ceiling = max(baseline, min(adaptMaxMultiplier*baseline, adaptHardCeiling))
	} else if ceiling <= baseline {
		return nil, fmt.Errorf("the reorder deadline ceiling %v must be above the baseline %v", ceiling, baseline)
	}
	return &adaptiveRecovery{baseline: baseline, deadline: baseline, ceiling: ceiling, skewFloor: baseline}, nil
}

// adapt reports whether the deadline moved. The skew floor applies at once; the
// rest is judged at most once per adaptInterval.
func (r *adaptiveRecovery) adapt(now time.Time, e recoveryEvidence) bool {
	floor := r.baseline
	if e.haveSkew {
		needed := math.Ceil(milliseconds(e.skew+skewMargin) / NackMaxDelayFraction)
		floor = min(r.ceiling, max(r.baseline, time.Duration(needed)*time.Millisecond))
	}
	if floor > r.deadline {
		r.deadline, r.skewFloor, r.skewSeen, r.nextFloor = floor, floor, now, 0
		r.increases++
		r.healthyEvals = 0
		return true
	}
	lapsed := r.trackSkew(now, floor)
	if !r.evaluated.IsZero() && now.Sub(r.evaluated) < adaptInterval {
		return lapsed
	}
	first := r.evaluated.IsZero()
	impaired := e.late > r.lastLate ||
		float64(e.worstRTT) > adaptRTTHeadroom*float64(r.deadline)
	r.evaluated, r.lastLate = now, e.late
	if first {
		return lapsed
	}
	if impaired {
		r.healthyEvals = 0
		return r.widen() || lapsed
	}
	return r.relax() || lapsed
}

// trackSkew follows a floor that is not above the deadline, and reports whether
// an old, wider one lapsed and took the deadline down with it. Without this one
// reading with 550 ms of spread would take 70 seconds of slow steps to wear off.
func (r *adaptiveRecovery) trackSkew(now time.Time, floor time.Duration) bool {
	if floor >= r.skewFloor {
		r.skewFloor, r.skewSeen, r.nextFloor = floor, now, 0
		return false
	}
	r.nextFloor = max(r.nextFloor, floor)
	if now.Sub(r.skewSeen) < skewHold {
		return false
	}
	r.deadline -= r.skewFloor - r.nextFloor
	r.skewFloor, r.skewSeen, r.nextFloor = r.nextFloor, now, 0
	r.decreases++
	return true
}

func (r *adaptiveRecovery) widen() bool {
	if r.deadline >= r.ceiling {
		return false
	}
	r.deadline = min(r.ceiling, r.deadline+adaptStep)
	r.increases++
	return true
}

func (r *adaptiveRecovery) relax() bool {
	if r.deadline <= r.skewFloor {
		return false
	}
	r.healthyEvals++
	if r.healthyEvals < adaptHealthyEvals {
		return false
	}
	r.healthyEvals = 0
	r.deadline = max(r.skewFloor, r.deadline-adaptStep)
	r.decreases++
	return true
}

// adapt re-judges the quickest leg, the reorder deadline and the duplicate fan-out. It is called
// when the agent probes and whenever the deadline timer wakes, so an idle bond
// gains no wakeup of its own.
func (t *Transport) adapt(now time.Time) {
	t.chooseQuickest()
	if t.cfg.DuplicateLossPct > 0 {
		t.sampleDuplicateLoss(now)
	}
	if t.recovery == nil {
		return
	}
	t.rxMu.Lock()
	defer t.rxMu.Unlock()
	e := recoveryEvidence{late: t.reassembler.Stats.TooLateDropped}
	t.linkMu.RLock()
	for id, rtt := range t.linkRTT {
		if t.carryingLocked(id) && t.reachedLocked(id, now) {
			e.worstRTT = max(e.worstRTT, rtt)
		}
	}
	e.skew, e.haveSkew = t.peerSkewLocked(now)
	t.linkMu.RUnlock()
	if !t.recovery.adapt(now, e) {
		return
	}
	deadline := t.recovery.deadline
	t.reassembler.reorderDeadline = deadline
	t.nacks.maxDelay = max(t.nacks.delay, nackCeiling(deadline))
	t.signalWake() // the timer was set for the old deadline
	log.Printf("adaptive recovery: reorder deadline now %v (nack ceiling %v)", deadline, t.nacks.maxDelay)
}

// peerSkewLocked is the spread between the round trips the far end reports for the
// carrying legs, known once two of them have a fresh reading. Requires linkMu.
func (t *Transport) peerSkewLocked(now time.Time) (time.Duration, bool) {
	var low, high time.Duration
	n := 0
	for id, r := range t.peerRTT {
		if !t.carryingLocked(id) || now.Sub(r.at) >= peerSilent {
			continue
		}
		if n == 0 || r.rtt < low {
			low = r.rtt
		}
		high = max(high, r.rtt)
		n++
	}
	return high - low, n >= 2
}

func (t *Transport) sampleDuplicateLoss(now time.Time) {
	t.linkMu.Lock()
	defer t.linkMu.Unlock()
	if now.Sub(t.duplicateSampled) < duplicateLossInterval {
		return
	}
	t.duplicateSampled = now
	threshold := t.cfg.DuplicateLossPct
	t.scheduler.UpdateDuplicateLoss(threshold, func(id uint8) (float64, bool) {
		return t.recordLocked(id).recentLoss(now, threshold)
	})
}
