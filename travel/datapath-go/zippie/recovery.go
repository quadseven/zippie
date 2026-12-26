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

	duplicateLossInterval = 2 * time.Second
)

// recoveryEvidence is what one evaluation judges. The counters are cumulative.
type recoveryEvidence struct {
	capped, abandoned uint64
	worstRTT          time.Duration
	skew              time.Duration
	haveSkew          bool
}

type adaptiveRecovery struct {
	baseline, deadline, ceiling time.Duration

	evaluated                 time.Time
	lastCapped, lastAbandoned uint64
	healthyEvals              int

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
	return &adaptiveRecovery{baseline: baseline, deadline: baseline, ceiling: ceiling}, nil
}

// adapt reports whether the deadline moved. The skew floor applies at once; the
// rest is judged at most once per adaptInterval.
func (r *adaptiveRecovery) adapt(now time.Time, e recoveryEvidence) bool {
	floor := r.baseline
	if e.haveSkew {
		needed := math.Ceil(milliseconds(e.skew+skewMargin) / NackMaxDelayFraction)
		floor = min(r.ceiling, max(r.baseline, time.Duration(needed)*time.Millisecond))
		if floor > r.deadline {
			r.deadline = floor
			r.increases++
			r.healthyEvals = 0
			return true
		}
	}
	if !r.evaluated.IsZero() && now.Sub(r.evaluated) < adaptInterval {
		return false
	}
	first := r.evaluated.IsZero()
	impaired := e.capped > r.lastCapped || e.abandoned > r.lastAbandoned ||
		float64(e.worstRTT) > adaptRTTHeadroom*float64(r.deadline)
	r.evaluated, r.lastCapped, r.lastAbandoned = now, e.capped, e.abandoned
	if first {
		return false
	}
	if impaired {
		r.healthyEvals = 0
		return r.widen()
	}
	return r.relax(floor)
}

func (r *adaptiveRecovery) widen() bool {
	if r.deadline >= r.ceiling {
		return false
	}
	r.deadline = min(r.ceiling, r.deadline+adaptStep)
	r.increases++
	return true
}

func (r *adaptiveRecovery) relax(floor time.Duration) bool {
	if r.deadline <= floor {
		return false
	}
	r.healthyEvals++
	if r.healthyEvals < adaptHealthyEvals {
		return false
	}
	r.healthyEvals = 0
	r.deadline = max(floor, r.deadline-adaptStep)
	r.decreases++
	return true
}

// adapt re-judges the reorder deadline and the duplicate fan-out. It is called
// when the agent probes and whenever the deadline timer wakes, so an idle bond
// gains no wakeup of its own.
func (t *Transport) adapt(now time.Time) {
	if t.cfg.DuplicateLossPct > 0 {
		t.sampleDuplicateLoss(now)
	}
	if t.recovery == nil {
		return
	}
	t.rxMu.Lock()
	defer t.rxMu.Unlock()
	e := recoveryEvidence{
		capped:    t.nacks.Capped,
		abandoned: t.reassembler.Stats.TooLateDropped + t.reassembler.Stats.GapsAbandoned,
	}
	t.linkMu.RLock()
	for id, rtt := range t.linkRTT {
		if t.reachedLocked(id, now) {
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

// peerSkewLocked is the spread between the round trips the far end reports,
// known once two paths have a fresh reading. Requires linkMu.
func (t *Transport) peerSkewLocked(now time.Time) (time.Duration, bool) {
	var low, high time.Duration
	n := 0
	for _, r := range t.peerRTT {
		if now.Sub(r.at) >= peerSilent {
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
