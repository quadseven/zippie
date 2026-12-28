package zippie

import (
	"encoding/binary"
	"math"
	"slices"
	"strconv"
	"sync/atomic"
	"time"
)

// What this process knows about each leg, for the agent that judges them.
//
// These mirror travel/bond-agent/zippie/transport.py, which the agent reads
// through the same port (DatapathPort). A number that meant something else here
// would change how a leg is judged on the day the engine changes.

const (
	// ipv4UDPHeaderBytes is what the metered link carries around each datagram
	// and the socket does not show.
	ipv4UDPHeaderBytes = 28
	// kaLossWindow is how many resolved probes a leg's loss is judged on.
	kaLossWindow = 40
	// peerSilent is how long without a frame before a leg no longer counts as
	// reaching the peer. The peer probes at least every 2 seconds.
	peerSilent = 30 * time.Second
	// evidenceAge bounds the probes that may widen duplication.
	evidenceAge = 120 * time.Second
)

// legRecord outlives the link. A lossy leg is dropped and adopted again all the
// time, and its loss and its metered bytes are facts about the radio, not about
// one adoption (#115). ForgetLink drops it when the path id changes owner.
// Everything but the byte counters is guarded by linkMu.
type legRecord struct {
	tx, rx atomic.Uint64

	lost     []bool // resolved probes, newest last, at most kaLossWindow
	replyID  uint64
	hasReply bool

	// The evidence duplicate widening may use: probes sent and resolved since
	// the leg last changed state. Old loss must not widen a healed bond.
	recent  []probeOutcome
	current map[uint64]struct{}
}

type probeOutcome struct {
	at   time.Time
	lost bool
}

type peerReading struct {
	rtt time.Duration
	at  time.Time
}

func (r *legRecord) lossPct() (pct, resolution float64, ok bool) {
	if len(r.lost) == 0 {
		return 0, 0, false
	}
	n := 0
	for _, lost := range r.lost {
		if lost {
			n++
		}
	}
	return 100 * float64(n) / float64(len(r.lost)), 100 / float64(len(r.lost)), true
}

func (r *legRecord) noteOutcome(probe uint64, lost bool, now time.Time) {
	if len(r.lost) == kaLossWindow {
		r.lost = append(r.lost[:0], r.lost[1:]...)
	}
	r.lost = append(r.lost, lost)
	if _, ok := r.current[probe]; !ok {
		return
	}
	delete(r.current, probe)
	if n := len(r.recent); n > 0 && now.Sub(r.recent[n-1].at) >= peerSilent {
		r.recent = r.recent[:0]
	}
	if len(r.recent) == kaLossWindow {
		r.recent = append(r.recent[:0], r.recent[1:]...)
	}
	r.recent = append(r.recent, probeOutcome{at: now, lost: lost})
}

func (r *legRecord) clearEvidence() {
	r.recent = r.recent[:0]
	r.current = make(map[uint64]struct{})
}

// recentLoss is the loss duplicate widening may act on, or false when there are
// too few fresh probes to tell the threshold from one unlucky probe.
func (r *legRecord) recentLoss(now time.Time, threshold float64) (float64, bool) {
	if n := len(r.recent); n == 0 || now.Sub(r.recent[n-1].at) >= peerSilent {
		return 0, false
	}
	total, lost := 0, 0
	for _, o := range r.recent {
		if now.Sub(o.at) > evidenceAge {
			continue
		}
		total++
		if o.lost {
			lost++
		}
	}
	if total == 0 || 100/float64(total) > threshold/2 {
		return 0, false
	}
	return 100 * float64(lost) / float64(total), true
}

// recordLocked returns the leg's record, creating it. Requires linkMu.
func (t *Transport) recordLocked(id uint8) *legRecord {
	r, ok := t.legs[id]
	if !ok {
		r = &legRecord{current: make(map[uint64]struct{})}
		t.legs[id] = r
	}
	return r
}

// setHealthLocked and setWeightLocked are the only way a live leg changes
// either, so its evidence is dropped whenever it enters or leaves use.
// Both require linkMu.
func (t *Transport) setHealthLocked(id uint8, healthy bool) {
	healthy = healthy && t.mayCarryLocked(id)
	if ps, ok := t.scheduler.Path(id); ok && ps.Healthy != healthy {
		t.recordLocked(id).clearEvidence()
	}
	t.scheduler.SetHealthy(id, healthy)
	t.wakeOnCarryingChange()
}

func (t *Transport) setWeightLocked(id uint8, weight int) {
	if ps, ok := t.scheduler.Path(id); ok && (ps.Weight > 0) != (weight > 0) {
		t.recordLocked(id).clearEvidence()
	}
	t.scheduler.SetWeight(id, weight)
	t.wakeOnCarryingChange()
}

// forgetRTTLocked drops every round trip time kept for a path id: this end's
// last and smoothed readings, the probes sent and not yet answered, and the
// reading the far end reported. Requires linkMu.
func (t *Transport) forgetRTTLocked(id uint8) {
	delete(t.linkRTT, id)
	delete(t.smoothRTT, id)
	delete(t.kaSent, id)
	delete(t.peerRTT, id)
}

// ForgetLink drops what RemoveLink keeps, because the path id now belongs to
// another leg (#163). The times measured on it were that leg's too.
func (t *Transport) ForgetLink(id uint8) {
	t.linkMu.Lock()
	defer t.linkMu.Unlock()
	t.forgetRTTLocked(id)
	if l, live := t.links[id]; live {
		// Still attached: the socket goes on, with a clean record.
		delete(t.legs, id)
		l.rec.Store(t.recordLocked(id))
		return
	}
	delete(t.legs, id)
}

// LegReport is one leg as the agent's port asks about it. A nil field is "not
// known", never zero.
type LegReport struct {
	Linked            bool     `json:"linked"`
	RTTMs             *float64 `json:"rtt_ms"`
	ReplyID           *uint64  `json:"reply_id"`
	RxAgeS            *float64 `json:"rx_age_s"`
	LossPct           *float64 `json:"loss_pct"`
	LossResolutionPct *float64 `json:"loss_resolution_pct"`
	TxBytes           uint64   `json:"tx_bytes"`
	RxBytes           uint64   `json:"rx_bytes"`
}

// LegReports describes every leg that has a record, attached or not, keyed by
// path id as JSON needs it.
func (t *Transport) LegReports() map[string]LegReport {
	now := time.Now()
	t.linkMu.RLock()
	defer t.linkMu.RUnlock()
	out := make(map[string]LegReport, len(t.legs))
	for id, r := range t.legs {
		_, linked := t.links[id]
		leg := LegReport{Linked: linked, TxBytes: r.tx.Load(), RxBytes: r.rx.Load()}
		if rtt, ok := t.linkRTT[id]; ok {
			ms := milliseconds(rtt)
			leg.RTTMs = &ms
		}
		if r.hasReply {
			probe := r.replyID
			leg.ReplyID = &probe
		}
		if at, ok := t.linkRX[id]; ok {
			age := now.Sub(at).Seconds()
			leg.RxAgeS = &age
		}
		if pct, resolution, ok := r.lossPct(); ok {
			leg.LossPct, leg.LossResolutionPct = &pct, &resolution
		}
		out[strconv.Itoa(int(id))] = leg
	}
	return out
}

func milliseconds(d time.Duration) float64 { return float64(d.Microseconds()) / 1000 }

// probePayload is the round trip this end last measured on the leg, in whole
// milliseconds. A Python home shares its downstream by it. Requires linkMu.
func (t *Transport) probePayloadLocked(id uint8) []byte {
	if t.toldToRestLocked(id) {
		return t.restPayloadLocked()
	}
	if t.shedLocked(id) {
		return probeOnly
	}
	rtt, ok := t.linkRTT[id]
	if !ok {
		return nil
	}
	ms := math.Min(math.MaxUint16, math.Max(0, math.Round(milliseconds(rtt))))
	return binary.BigEndian.AppendUint16(nil, uint16(ms))
}

// carryingLocked reports whether this leg is one the scheduler sends on. Requires linkMu.
func (t *Transport) carryingLocked(id uint8) bool {
	var ids [8]uint8
	return slices.Contains(t.scheduler.carryingPaths(ids[:0]), id)
}

// shedLocked reports whether other legs carry and this one does not. With none
// carrying there is nothing to tell apart. Requires linkMu.
func (t *Transport) shedLocked(id uint8) bool {
	return t.scheduler.HealthyCount() > 0 && !t.carryingLocked(id)
}

// notePeerRTT keeps the round trip the far end put on its own probe.
func (t *Transport) notePeerRTT(f Frame) {
	if !f.IsKeepalive() || f.IsKeepaliveReply() || len(f.Payload) != 2 {
		return
	}
	rtt := time.Duration(binary.BigEndian.Uint16(f.Payload)) * time.Millisecond
	t.linkMu.Lock()
	t.peerRTT[f.PathID] = peerReading{rtt: rtt, at: time.Now()}
	t.linkMu.Unlock()
}

// answersProbe reports whether f answers a probe still outstanding on this leg.
func (t *Transport) answersProbe(f Frame, l *link) bool {
	if l == nil || !f.IsKeepalive() || !f.IsKeepaliveReply() {
		return false
	}
	t.linkMu.RLock()
	defer t.linkMu.RUnlock()
	_, ok := t.kaSent[l.ep.PathID][f.Seq]
	return ok
}

// resetProbes drops what was measured against a peer that has restarted. The
// probe whose answer proved the restart stays, so it can still be timed.
func (t *Transport) resetProbes(f Frame, l *link, keep bool) {
	t.linkMu.Lock()
	defer t.linkMu.Unlock()
	var sent time.Time
	if keep {
		sent = t.kaSent[l.ep.PathID][f.Seq]
	}
	clear(t.kaSent)
	clear(t.peerRTT)
	for _, r := range t.legs {
		r.hasReply = false
		r.clearEvidence()
	}
	if keep {
		t.kaSent[l.ep.PathID] = map[uint64]time.Time{f.Seq: sent}
	}
}

// settleReplyLocked times the probe this reply answers, and counts every older
// one still outstanding as lost: a leg answers in order. Requires linkMu.
func (t *Transport) settleReplyLocked(id uint8, probe uint64, now time.Time) {
	outstanding := t.kaSent[id]
	at, ok := outstanding[probe]
	if !ok {
		return
	}
	delete(outstanding, probe)
	r := t.recordLocked(id)
	rtt := now.Sub(at)
	t.linkRTT[id] = rtt
	if smooth, ok := t.smoothRTT[id]; ok {
		rtt = smooth + (rtt-smooth)/4
	}
	t.smoothRTT[id] = rtt
	r.replyID, r.hasReply = probe, true
	r.noteOutcome(probe, false, now)
	for older := range outstanding {
		if older < probe {
			delete(outstanding, older)
			r.noteOutcome(older, true, now)
		}
	}
}

// expireProbesLocked gives up on probes more than kaOutstandingMax behind, so a
// leg that never answers keeps no timestamp per probe. Requires linkMu.
func (t *Transport) expireProbesLocked(id uint8, now time.Time) {
	outstanding := t.kaSent[id]
	for len(outstanding) > kaOutstandingMax {
		oldest := uint64(math.MaxUint64)
		for probe := range outstanding {
			oldest = min(oldest, probe)
		}
		delete(outstanding, oldest)
		t.recordLocked(id).noteOutcome(oldest, true, now)
	}
}

// reachedLocked reports whether the peer has been heard on this leg lately.
// Requires linkMu.
func (t *Transport) reachedLocked(id uint8, now time.Time) bool {
	at, ok := t.linkRX[id]
	return ok && now.Sub(at) < peerSilent
}
