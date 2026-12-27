package zippie

import (
	"encoding/binary"
	"log"
	"time"
)

// The quick takeover by a reserve leg.
//
// The agent judges a leg once a second and calls it dead after six seconds of
// silence, which is right for a leg among others and far too long for a call when
// it was the only one. So the agent hands over the next reserve in advance. Its
// socket is open and it stays silent: the reserve is the leg with the data limit,
// and home shares its downstream with every leg it hears.
//
// The engine sees every packet, so it can tell in half a second. When packets go
// out and nothing at all comes back on the legs that carry, it probes them, and
// when the probes stay unanswered too, the reserve carries until one of them has
// answered steadily again, or until the agent has decided for itself.

const (
	takeoverTick = 50 * time.Millisecond
	// A slow leg is not a dead one: silence counts from this many round trips.
	takeoverRTTs = 4
	// takeoverMax bounds that wait, for a leg whose round trip is a second.
	takeoverMax = time.Second
	// stalledProbeEvery is how often a silent leg is asked while a reserve carries.
	stalledProbeEvery = 200 * time.Millisecond
	// A leg is back when it has answered for this long without a pause.
	takeoverSteady = time.Second
	takeoverPause  = 3 * stalledProbeEvery
	restNotices    = 3
)

// probeOnly on a probe tells home that this leg is probed and carries nothing (#647).
// An older home answers it like any other.
var probeOnly = []byte{0}

// restPayloadLocked on a probe tells home that this leg is not used, so nothing may
// go down it. It names the number of the next packet: one with a lower number that
// arrives later was only late, and does not put the leg back in use. An older home
// answers such a probe like any other. Requires linkMu.
func (t *Transport) restPayloadLocked() []byte {
	return binary.BigEndian.AppendUint64([]byte{0}, t.scheduler.seq)
}

// wakeByte makes a sleeping phone bring its radio up before it is needed. It is no
// frame, so home drops it unread and does not learn the leg from it.
var wakeByte = []byte{0}

// takeover is the state of the watch. Guarded by linkMu, but for the clocks only
// the watch itself touches.
type takeover struct {
	active  bool
	stalled map[uint8]time.Time // silent leg -> answering again since, or zero
	since   time.Time
	// benched legs were still silent at the return. The agent may call one healthy
	// for seconds more, so each stays out until it is heard.
	benched map[uint8]*link

	unanswered time.Time // packets have gone out without an answer since
	heard      time.Time
	probed     time.Time
	woken      bool
	// notices is how often each leg's new part, in use or at rest, is still told
	// to home. One notice can be lost.
	notices map[uint8]int
}

// mayCarryLocked says whether the takeover lets a leg carry. Requires linkMu.
func (t *Transport) mayCarryLocked(id uint8) bool {
	if l, ok := t.links[id]; ok && l.reserve.Load() {
		return t.takeover.active
	}
	return !t.toldToRestLocked(id)
}

// toldToRestLocked says whether every probe of this leg has to tell home that it is
// not in use. Requires linkMu.
func (t *Transport) toldToRestLocked(id uint8) bool {
	_, stalled := t.takeover.stalled[id]
	l, benched := t.takeover.benched[id]
	return stalled || benched && l == t.links[id]
}

// heardLocked lets a benched leg back in and has home told so. Requires linkMu.
func (t *Transport) heardLocked(id uint8) {
	if _, ok := t.takeover.benched[id]; ok {
		delete(t.takeover.benched, id)
		t.takeover.notices[id] = restNotices
	}
}

// restUsedLocked has home told that a leg it knows is a reserve now. One that was
// never used stays unknown to it. Requires linkMu.
func (t *Transport) restUsedLocked(l *link) {
	delete(t.takeover.notices, l.ep.PathID)
	if l.reserve.Load() && !t.takeover.active && t.recordLocked(l.ep.PathID).tx.Load() > 0 {
		t.takeover.notices[l.ep.PathID] = restNotices
	}
}

// setReserve turns a leg into a reserve or into an ordinary leg, in place.
func (t *Transport) setReserve(id uint8, reserve bool) {
	t.linkMu.Lock()
	defer t.linkMu.Unlock()
	if l, ok := t.links[id]; ok && l.reserve.Load() != reserve {
		l.reserve.Store(reserve)
		t.restUsedLocked(l)
		t.setHealthLocked(id, true)
	}
}

// resting reports whether this leg is a reserve that is not needed now. Home probes
// a leg for a while after it was used, and an answer would keep it in use.
func (t *Transport) resting(l *link) bool {
	if !l.reserve.Load() {
		return false
	}
	t.linkMu.RLock()
	defer t.linkMu.RUnlock()
	return !t.takeover.active
}

func (t *Transport) watchTakeover() {
	defer t.wg.Done()
	tick := time.NewTicker(takeoverTick)
	defer tick.Stop()
	for {
		select {
		case <-t.stop:
			return
		case now := <-tick.C:
			t.takeoverStep(now)
		}
	}
}

// takeoverStep is one look at the legs.
func (t *Transport) takeoverStep(now time.Time) {
	t.linkMu.Lock()
	var reserves []*link
	for _, l := range t.links {
		if l.reserve.Load() {
			reserves = append(reserves, l)
		}
	}
	w := &t.takeover
	restPayload := t.restPayloadLocked()
	var probe, wake, rest []*link
	if w.active {
		rest = t.watchReturnLocked(now, reserves)
	} else {
		if len(reserves) > 0 {
			probe, wake = t.watchSilenceLocked(now, reserves)
		}
		// Not when the reserve has just started to carry: a notice to rest
		// would send home's traffic away from the one leg that works.
		if !w.active {
			var used []*link
			for id, left := range w.notices {
				l, ok := t.links[id]
				if !ok || left == 0 {
					delete(w.notices, id)
					continue
				}
				w.notices[id]--
				if l.reserve.Load() {
					rest = append(rest, l)
				} else {
					used = append(used, l)
				}
			}
			probe = append(probe, used...)
		}
	}
	t.linkMu.Unlock()

	for _, l := range wake {
		t.sendControlOnLink(l, wakeByte)
	}
	for _, l := range probe {
		t.sendUncounted(l, nil)
	}
	for _, l := range rest {
		t.sendUncounted(l, restPayload)
	}
}

// watchSilenceLocked looks for legs that carry and have all gone silent.
func (t *Transport) watchSilenceLocked(now time.Time, reserves []*link) (probe, wake []*link) {
	w := &t.takeover
	carrying := t.scheduler.carryingPaths(nil)
	var heard time.Time
	limit := time.Duration(0)
	for _, id := range carrying {
		if at := t.linkRX[id]; at.After(heard) {
			heard = at
		}
		// A leg that is not measured yet says nothing about how long to wait.
		if rtt := t.smoothRTT[id] * takeoverRTTs; rtt > 0 && (limit == 0 || rtt < limit) {
			limit = rtt
		}
		if l, ok := t.links[id]; ok {
			probe = append(probe, l)
		}
	}
	limit = max(t.cfg.TakeoverAfter, min(limit, takeoverMax))
	sent := time.Unix(0, t.lastPayloadNano.Load())
	if !sent.After(heard) || now.Sub(sent) > takeoverMax {
		w.unanswered, w.woken = time.Time{}, false
		return nil, nil
	}
	if w.unanswered.IsZero() || !heard.Equal(w.heard) {
		w.unanswered, w.heard, w.woken = now, heard, false
	}
	silent := now.Sub(w.unanswered)
	if len(carrying) > 0 && silent < limit {
		// Not every packet has an answer. Ask, before silence means anything.
		if silent < limit/2 || now.Sub(w.probed) < limit/4 {
			return nil, nil
		}
		w.probed = now
		// The first question has had time to be answered.
		if !w.woken && silent >= limit*3/4 {
			w.woken, wake = true, reserves
		}
		return probe, wake
	}

	w.active, w.since, w.stalled, w.benched = true, now, make(map[uint8]time.Time), nil
	for id, l := range t.links {
		if !l.reserve.Load() {
			delete(w.notices, id)
			w.stalled[id] = time.Time{}
			t.setHealthLocked(id, false)
		}
	}
	for _, l := range reserves {
		delete(w.notices, l.ep.PathID)
		t.setHealthLocked(l.ep.PathID, true)
	}
	w.unanswered, w.woken = time.Time{}, false
	t.Stats.Takeovers.Add(1)
	log.Printf("takeover: nothing came back for %d ms on %d leg(s), the reserve carries",
		silent.Milliseconds(), len(carrying))
	return nil, nil
}

// watchReturnLocked ends the takeover when a silent leg is back. Until then it
// returns the legs to ask, with word that they are not in use: home may hear them
// while they do not hear home.
func (t *Transport) watchReturnLocked(now time.Time, reserves []*link) (probe []*link) {
	w := &t.takeover
	reserveAnswers := false
	for _, l := range reserves {
		reserveAnswers = reserveAnswers || t.linkRX[l.ep.PathID].After(w.since)
	}
	// Waiting is only safe on a reserve that is known to work.
	ready := func(id uint8) bool {
		steady := w.stalled[id]
		return !steady.IsZero() && (!reserveAnswers || now.Sub(steady) >= takeoverSteady)
	}
	back := false
	for id, steady := range w.stalled {
		l, ok := t.links[id]
		if !ok {
			delete(w.stalled, id)
			continue
		}
		probe = append(probe, l)
		heard := t.linkRX[id]
		switch {
		case !heard.After(w.since) || now.Sub(heard) > takeoverPause:
			w.stalled[id] = time.Time{}
		case steady.IsZero():
			w.stalled[id] = now
		}
		if ps, _ := t.scheduler.Path(id); ps.Weight > 0 {
			back = back || ready(id)
		}
	}
	// The agent has judged for itself: a leg that is neither silent nor a reserve
	// carries, or there is no reserve left.
	agent := len(reserves) == 0
	for id, l := range t.links {
		ps, _ := t.scheduler.Path(id)
		if _, stalled := w.stalled[id]; !stalled && !l.reserve.Load() && ps.Healthy && ps.Weight > 0 {
			agent = true
		}
	}
	if !back && !agent {
		if now.Sub(w.probed) < stalledProbeEvery {
			return nil
		}
		w.probed = now
		return probe
	}

	healthy := make(map[uint8]bool, len(w.stalled))
	for id := range w.stalled {
		healthy[id] = ready(id)
	}
	w.active, w.stalled, w.benched = false, nil, make(map[uint8]*link)
	for id, ok := range healthy {
		if ok {
			w.notices[id] = restNotices
		} else {
			w.benched[id] = t.links[id]
		}
		t.setHealthLocked(id, ok)
	}
	for _, l := range reserves {
		t.setHealthLocked(l.ep.PathID, false)
		w.notices[l.ep.PathID] = restNotices
	}
	log.Printf("takeover: over after %d ms", now.Sub(w.since).Milliseconds())
	return nil
}

// sendUncounted probes a leg without putting the probe on its record. Several a
// second go into a leg that is known to be silent, and counted as loss they would
// keep it out of the bond long after it is back.
func (t *Transport) sendUncounted(l *link, payload []byte) {
	t.linkMu.Lock()
	t.kaProbe++
	probe := t.kaProbe
	if payload == nil && t.shedLocked(l.ep.PathID) {
		payload = probeOnly
	}
	t.linkMu.Unlock()
	t.sendControlOnLink(l, Frame{Seq: probe, PathID: l.ep.PathID, Flags: FlagKeepalive, Payload: payload,
		Epoch: t.cfg.Epoch}.PackAuth(t.signIdent(), t.auth))
}
