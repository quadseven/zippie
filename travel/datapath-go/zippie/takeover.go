package zippie

import (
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

// restPayload on a probe tells home to send nothing more down this leg. An older
// home answers it like any other probe.
var restPayload = []byte{0}

// wakeByte makes a sleeping phone bring its radio up before it is needed. It is no
// frame, so home drops it unread and does not learn the leg from it.
var wakeByte = []byte{0}

// takeover is the state of the watch. Guarded by linkMu, but for the clocks only
// the watch itself touches.
type takeover struct {
	active  bool
	stalled map[uint8]time.Time // silent leg -> answering again since, or zero
	since   time.Time

	unanswered time.Time // packets have gone out without an answer since
	heard      time.Time
	probed     time.Time
	woken      bool
	resting    map[uint8]int // reserve -> rest notices still to send
}

// mayCarryLocked says whether the takeover lets a leg carry. Requires linkMu.
func (t *Transport) mayCarryLocked(id uint8) bool {
	if l, ok := t.links[id]; ok && l.reserve.Load() {
		return t.takeover.active
	}
	_, stalled := t.takeover.stalled[id]
	return !stalled
}

// restUsedLocked has home told that a leg it knows is a reserve now. One that was
// never used stays unknown to it. Requires linkMu.
func (t *Transport) restUsedLocked(l *link) {
	delete(t.takeover.resting, l.ep.PathID)
	if l.reserve.Load() && !t.takeover.active && t.recordLocked(l.ep.PathID).tx.Load() > 0 {
		t.takeover.resting[l.ep.PathID] = restNotices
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
	var probe, wake, rest []*link
	if w.active {
		probe, rest = t.watchReturnLocked(now, reserves)
	} else {
		for id, left := range w.resting {
			if l, ok := t.links[id]; ok && left > 0 {
				w.resting[id]--
				rest = append(rest, l)
			} else {
				delete(w.resting, id)
			}
		}
		if len(reserves) > 0 {
			probe, wake = t.watchSilenceLocked(now, reserves)
		}
	}
	t.linkMu.Unlock()

	for _, l := range wake {
		t.sendOnLink(l, wakeByte)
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
		if rtt := t.smoothRTT[id] * takeoverRTTs; limit == 0 || rtt < limit {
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

	w.active, w.since, w.stalled = true, now, make(map[uint8]time.Time)
	for id, l := range t.links {
		if !l.reserve.Load() {
			w.stalled[id] = time.Time{}
			t.setHealthLocked(id, false)
		}
	}
	for _, l := range reserves {
		delete(w.resting, l.ep.PathID)
		t.setHealthLocked(l.ep.PathID, true)
	}
	w.unanswered, w.woken = time.Time{}, false
	t.Stats.Takeovers.Add(1)
	log.Printf("takeover: nothing came back for %d ms on %d leg(s), the reserve carries",
		silent.Milliseconds(), len(carrying))
	return nil, nil
}

// watchReturnLocked asks the silent legs and ends the takeover when one is back.
func (t *Transport) watchReturnLocked(now time.Time, reserves []*link) (probe, rest []*link) {
	w := &t.takeover
	reserveAnswers := false
	for _, l := range reserves {
		reserveAnswers = reserveAnswers || t.linkRX[l.ep.PathID].After(w.since)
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
			continue
		case steady.IsZero():
			steady = now
			w.stalled[id] = now
		}
		// Waiting is only safe on a reserve that is known to work.
		if ps, _ := t.scheduler.Path(id); ps.Weight > 0 {
			back = back || !reserveAnswers || now.Sub(steady) >= takeoverSteady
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
			return nil, nil
		}
		w.probed = now
		return probe, nil
	}

	stalled := w.stalled
	w.active, w.stalled = false, nil
	for id := range stalled {
		// One that is still silent stays out until it is heard or the agent says so.
		t.setHealthLocked(id, t.linkRX[id].After(w.since))
	}
	for _, l := range reserves {
		t.setHealthLocked(l.ep.PathID, false)
		w.resting[l.ep.PathID] = restNotices
	}
	log.Printf("takeover: over after %d ms", now.Sub(w.since).Milliseconds())
	return nil, nil
}

// sendUncounted probes a leg without putting the probe on its record. Several a
// second go into a leg that is known to be silent, and counted as loss they would
// keep it out of the bond long after it is back.
func (t *Transport) sendUncounted(l *link, payload []byte) {
	t.linkMu.Lock()
	t.kaProbe++
	probe := t.kaProbe
	t.linkMu.Unlock()
	t.sendOnLink(l, Frame{Seq: probe, PathID: l.ep.PathID, Flags: FlagKeepalive, Payload: payload,
		Epoch: t.cfg.Epoch}.PackAuth(t.signIdent(), t.auth))
}
