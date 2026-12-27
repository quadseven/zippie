package zippie

import (
	"sort"
	"time"
)

// NackTracker decides WHEN to ask for a missing sequence.
//
// Asking immediately would flood the bond with requests for packets that are
// merely taking the slower leg; on paths that differ by ~60ms that is most of
// them. So a gap is noted, and only becomes due after nackDelay - long enough
// that ordinary reordering has resolved itself, short enough to still beat the
// reorder deadline.
//
// A FIXED DELAY ALONE IS NOT ENOUGH (#108). Once one leg's latency exceeds
// nackDelay, every frame that leg carries arrives after its own gap has
// already been declared due, so every one of them gets asked for - and the
// cost stops depending on how bad the leg is; a bond whose legs differ by
// more than nackDelay is the ordinary case for wifi plus cellular, not an
// edge case. Ported from the Python fix (transport.py / retransmit.py,
// quadseven/zippie#116): frames carry the leg they were sent on (Frame.PathID),
// so a gap is only worth asking for once every leg still in play has
// delivered something newer than it - see progressGate. A leg that is merely
// slow has not, so its frames are waited out for as long as they actually
// take; a leg that dropped the packet has, with its very next frame, so
// genuine loss is still asked for at the same nackDelay it always was.
//
// WITH ONE LEG CARRYING there is no slower leg, so a gap is a loss: it is asked
// for after quickDelay, and asked for again when no answer comes (#757).
type NackTracker struct {
	delay    time.Duration
	maxDelay time.Duration
	pending  map[uint64]time.Time
	asked    map[uint64]askRecord
	// quickDelay replaces delay while one leg carries. Zero keeps the ordinary
	// wait and asks for each sequence once.
	quickDelay time.Duration
	// answerTime and answerVar are the smoothed time from a request to its
	// answer and how far it strays, kept the way RFC 6298 keeps a round trip.
	answerTime time.Duration
	answerVar  time.Duration
	// streamSince is when the first leg of this stream was heard.
	streamSince time.Time
	// retryQueue holds the open requests in the order they were sent.
	retryQueue []gapEntry
	// Sequence min-heap for O(1) non-expiring and O((k + stale) log N)
	// expiring ForgetBefore without scanning pending. Lazy-deleted: Resolve
	// leaves stale entries in place, and empty/reset/reanchor clear the slice.
	seqHeap []uint64
	// Indexed queues for O(1) amortized Due and NextDeadline:
	//   delayQueue:    FIFO of newly noted gaps waiting for delay
	//   gatedHeap:     sequence min-heap of gaps past delay held by progressGate
	//   maxDelayQueue: FIFO of gate-held gaps waiting for maxDelay
	delayQueue    []gapEntry
	delayHead     int
	gatedHeap     []uint64
	maxDelayQueue []gapEntry
	maxDelayHead  int

	// How far ForgetBefore has already purged. Purging is idempotent, and
	// while a gap is open the stream does not move, so the unguarded version
	// re-walked every pending sequence per packet and removed nothing. That
	// was the second O(n) in the receive hot path (#2169).
	forgottenBelow uint64

	// HIGHEST SEQUENCE EACH LEG HAS BEEN SEEN TO CARRY, keyed by the leg the
	// SENDER put the frame on (Frame.PathID) - the only per-leg identity a
	// receiver has, since home listens on one socket and every travel leg
	// sprays to it. One entry per leg, so this stays a handful of ints however
	// long the session runs.
	legSeq map[uint8]uint64
	// Used only to tell "slow" from "gone": the mark and when it was first
	// seen at that value. Maintained in progressGate rather than Resolve, so
	// the receive hot path pays one map store and no clock read.
	legWatch map[uint8]legMark

	NacksSent uint64
	// Repeated counts the requests sent again because no answer came. NacksSent
	// counts each sequence once.
	Repeated  uint64
	Abandoned uint64
	// Reordered counts gaps that closed on their own before any NACK went
	// out: reordering absorbed rather than paid for. Under skew this is one
	// for one what NacksSent used to be before #108.
	Reordered uint64
	// Capped counts NACKs sent although the leg gate never cleared - asked
	// for because the wait ran out, not because any leg proved the gap real.
	// Climbing means the spread between legs has outgrown what the reorder
	// deadline leaves room to wait out.
	Capped uint64
	// Recovery* time the gaps that were asked for and then filled.
	RecoveryCount   uint64
	RecoveryTotalMs uint64
	RecoveryMaxMs   uint64

	now func() time.Time
}

// legMark is one leg's forward-progress bookkeeping: the highest sequence it
// has been credited with, and when that value was first observed.
type legMark struct {
	seq   uint64
	since time.Time
}

// askRecord is what is known about a sequence that was asked for.
type askRecord struct {
	first, last time.Time
	times       int
}

const (
	// QuickNackDelay forgives the small reordering inside one leg.
	QuickNackDelay = 2 * time.Millisecond
	// legQuiet is how long a leg must have carried nothing before the bond
	// counts as having one leg. A leg with little traffic must not look gone. A
	// new stream waits as long, because a slower leg may not have been heard yet.
	legQuiet = time.Second
	// maxAsks is one more than the sender answers, for a request that was lost.
	maxAsks = MaxResendsPerSeq + 1
	// The wait before a repeat: firstRetry until an answer was timed, then the
	// answer time and a margin, kept between the other two.
	firstRetry = 100 * time.Millisecond
	minRetry   = 20 * time.Millisecond
	maxRetry   = 250 * time.Millisecond
)

type gapEntry struct {
	seq   uint64
	since time.Time
}

// NewNackTracker builds a tracker whose floor is delay and whose ceiling on
// how long a gap may be held waiting for leg evidence is maxDelay.
//
// maxDelay is silently raised to delay if given lower: the ceiling can never
// usefully be below the floor, and a caller that passes zero (leaving it
// unset) gets exactly the pre-#108 behaviour - the gate can never delay
// anything, so the tracker asks on the constant alone.
func NewNackTracker(delay, maxDelay time.Duration) *NackTracker {
	if maxDelay < delay {
		maxDelay = delay
	}
	return &NackTracker{
		delay:         delay,
		maxDelay:      maxDelay,
		pending:       make(map[uint64]time.Time, 256),
		asked:         make(map[uint64]askRecord, 256),
		seqHeap:       make([]uint64, 0, 256),
		delayQueue:    make([]gapEntry, 0, 256),
		gatedHeap:     make([]uint64, 0, 256),
		maxDelayQueue: make([]gapEntry, 0, 256),
		legSeq:        make(map[uint8]uint64, 4),
		legWatch:      make(map[uint8]legMark, 4),
		now:           time.Now,
	}
}

func (n *NackTracker) NoteGap(missing []uint64) {
	now := n.now()
	for _, s := range missing {
		if _, exists := n.pending[s]; !exists {
			n.pending[s] = now
			n.seqHeap = heapPushUint64(n.seqHeap, s)
			n.delayQueue = append(n.delayQueue, gapEntry{seq: s, since: now})
		}
	}
}

func (n *NackTracker) clearIndexes() {
	n.seqHeap = n.seqHeap[:0]
	n.delayQueue = n.delayQueue[:0]
	n.delayHead = 0
	n.gatedHeap = n.gatedHeap[:0]
	n.maxDelayQueue = n.maxDelayQueue[:0]
	n.maxDelayHead = 0
	n.retryQueue = n.retryQueue[:0]
}

// quick reports whether the quick request applies: it is switched on, and
// exactly one leg carries.
func (n *NackTracker) quick(now time.Time) bool {
	if n.quickDelay <= 0 || now.Sub(n.streamSince) <= legQuiet {
		return false
	}
	carrying := 0
	for pathID, seq := range n.legSeq {
		mark, seen := n.legWatch[pathID]
		if !seen || mark.seq != seq || now.Sub(mark.since) <= legQuiet {
			carrying++
		}
	}
	return carrying == 1
}

// floor is how long a gap waits before anything is asked for.
func (n *NackTracker) floor(quick bool) time.Duration {
	if quick {
		return min(n.quickDelay, n.delay)
	}
	return n.delay
}

// noteAnswer times the answer to a request. Which of several requests was
// answered is not known, so then only the mean moves, by the time since the
// first: were it ignored, a link that slowed down would never be learned.
func (n *NackTracker) noteAnswer(a askRecord, now time.Time) {
	took := now.Sub(a.first)
	if n.answerTime == 0 {
		n.answerTime, n.answerVar = took, took/2
		return
	}
	off := took - n.answerTime
	n.answerTime += off / 8
	if a.times == 1 {
		n.answerVar += (max(off, -off) - n.answerVar) / 4
	}
}

func (n *NackTracker) retryAfter() time.Duration {
	if n.answerTime == 0 {
		return firstRetry
	}
	return min(maxRetry, max(minRetry, n.answerTime+max(4*n.answerVar, 10*time.Millisecond)))
}

// ask marks seq as asked for now.
func (n *NackTracker) ask(seq uint64, now time.Time, out []uint64) []uint64 {
	a, again := n.asked[seq]
	if again {
		n.Repeated++
	} else {
		n.NacksSent++
		a.first = now
	}
	a.last = now
	a.times++
	n.asked[seq] = a
	if n.quickDelay > 0 && a.times < maxAsks {
		n.retryQueue = append(n.retryQueue, gapEntry{seq: seq, since: now})
	}
	return append(out, seq)
}

// pruneRetries drops requests that were answered or given up, and returns the
// oldest one still open.
func (n *NackTracker) pruneRetries() (gapEntry, bool) {
	for i, e := range n.retryQueue {
		if a, open := n.asked[e.seq]; open && a.last.Equal(e.since) {
			n.retryQueue = n.retryQueue[i:]
			return e, true
		}
	}
	n.retryQueue = n.retryQueue[:0]
	return gapEntry{}, false
}

// drainRetries repeats the requests whose answer is overdue. With more than one
// leg carrying it lets them go: the answer may be on a slower leg.
func (n *NackTracker) drainRetries(now time.Time, quick bool, out []uint64) []uint64 {
	for {
		e, open := n.pruneRetries()
		if !open || now.Sub(e.since) < n.retryAfter() {
			return out
		}
		n.retryQueue = n.retryQueue[1:]
		if quick {
			out = n.ask(e.seq, now, out)
		}
	}
}

func (n *NackTracker) isUnaskedPending(seq uint64) bool {
	if _, ok := n.pending[seq]; !ok {
		return false
	}
	_, asked := n.asked[seq]
	return !asked
}

func heapPushUint64(h []uint64, v uint64) []uint64 {
	h = append(h, v)
	i := len(h) - 1
	for i > 0 {
		parent := (i - 1) / 2
		if h[parent] <= h[i] {
			break
		}
		h[parent], h[i] = h[i], h[parent]
		i = parent
	}
	return h
}

func heapSiftDownUint64(h []uint64, i int) {
	n := len(h)
	for {
		left := 2*i + 1
		if left >= n {
			break
		}
		smallest := left
		if right := left + 1; right < n && h[right] < h[left] {
			smallest = right
		}
		if h[i] <= h[smallest] {
			break
		}
		h[i], h[smallest] = h[smallest], h[i]
		i = smallest
	}
}

func heapPopUint64(h []uint64) ([]uint64, uint64) {
	min := h[0]
	last := len(h) - 1
	h[0] = h[last]
	h = h[:last]
	if len(h) > 0 {
		heapSiftDownUint64(h, 0)
	}
	return h, min
}

func heapifyUint64(h []uint64) {
	for i := len(h)/2 - 1; i >= 0; i-- {
		heapSiftDownUint64(h, i)
	}
}

// Resolve is called when the packet turns up, late or via retransmit.
//
// provesLeg must be false whenever the frame cannot be trusted as evidence
// that pathID made forward progress - exactly a retransmit (FlagRetransmit):
// it deliberately went out on a leg OTHER than the one that lost the packet,
// so it carries a sequence far ahead of anything else that leg's own traffic
// has reached. Crediting it would let one answered NACK unblock every gap
// behind it and restart the storm this gate exists to stop. pathID is
// ignored when provesLeg is false.
func (n *NackTracker) Resolve(seq uint64, pathID uint8, provesLeg bool) {
	if since, pending := n.pending[seq]; pending {
		if a, asked := n.asked[seq]; asked {
			now := n.now()
			n.noteAnswer(a, now)
			took := uint64(max(0, now.Sub(since).Round(time.Millisecond).Milliseconds()))
			n.RecoveryCount++
			n.RecoveryTotalMs += took
			n.RecoveryMaxMs = max(n.RecoveryMaxMs, took)
		} else {
			// Missing, never asked for, and here it is: reordering absorbed
			// rather than paid for.
			n.Reordered++
		}
	}
	delete(n.pending, seq)
	delete(n.asked, seq)
	if len(n.pending) == 0 {
		n.clearIndexes()
	} else {
		n.maybeCompactIndexes()
	}
	if provesLeg {
		// MONOTONE, and never conditioned on whether this sequence had
		// already been asked for. A leg slower than delay has every one of
		// its frames asked for before it lands, including its first - so a
		// mark that refused to move for an asked sequence would never be set
		// at all, and the leg would sit permanently outside the gate: the one
		// case this exists for would be the one case it never reached.
		if len(n.legSeq) == 0 {
			n.streamSince = n.now()
		}
		if cur, ok := n.legSeq[pathID]; !ok || seq > cur {
			n.legSeq[pathID] = seq
		}
	}
}

// progressGate returns the highest sequence EVERY leg still in play has
// delivered - the MINIMUM over legs, not the maximum - and false if no leg
// has been heard from at all.
//
// THE MINIMUM, because a bond is only out of excuses for a sequence once
// there is no leg left that could still be carrying it.
//
// A LEG THAT HAS STOPPED DELIVERING IS NOT AN EXCUSE to keep waiting, or a
// bond running with one dead leg - the ordinary case this whole mechanism
// exists for - would pay the full ceiling on every recovery for as long as
// that leg stayed dead. "Stopped" is measured as "this leg's mark has not
// moved since it was last looked at, for longer than the ceiling anyway" -
// which a leg that is merely slow never satisfies, since it keeps
// delivering, just further behind.
func (n *NackTracker) progressGate(now time.Time) (uint64, bool) {
	var lowest uint64
	have := false
	for pathID, seq := range n.legSeq {
		mark, seen := n.legWatch[pathID]
		if !seen || mark.seq != seq {
			n.legWatch[pathID] = legMark{seq: seq, since: now}
		} else if now.Sub(mark.since) > n.maxDelay {
			continue
		}
		if !have || seq < lowest {
			lowest, have = seq, true
		}
	}
	return lowest, have
}

// maybeCompactIndexes bounds lazy-deleted stale entries across all queues and
// heaps whenever stale entries outnumber live pending gaps.
func (n *NackTracker) maybeCompactIndexes() {
	live := len(n.pending)
	const minCompact = 512
	if len(n.seqHeap) > 2*live && len(n.seqHeap) > minCompact {
		dst := 0
		for _, s := range n.seqHeap {
			if _, ok := n.pending[s]; ok {
				n.seqHeap[dst] = s
				dst++
			}
		}
		n.seqHeap = n.seqHeap[:dst]
		heapifyUint64(n.seqHeap)
	}
	if len(n.gatedHeap) > 2*live && len(n.gatedHeap) > minCompact {
		dst := 0
		for _, s := range n.gatedHeap {
			if n.isUnaskedPending(s) {
				n.gatedHeap[dst] = s
				dst++
			}
		}
		n.gatedHeap = n.gatedHeap[:dst]
		heapifyUint64(n.gatedHeap)
	}
	if len(n.delayQueue)-n.delayHead > 2*live && len(n.delayQueue) > minCompact {
		n.delayQueue = n.compactGapQueue(n.delayQueue, n.delayHead)
		n.delayHead = 0
	}
	if len(n.maxDelayQueue)-n.maxDelayHead > 2*live && len(n.maxDelayQueue) > minCompact {
		n.maxDelayQueue = n.compactGapQueue(n.maxDelayQueue, n.maxDelayHead)
		n.maxDelayHead = 0
	}
}

func (n *NackTracker) compactGapQueue(q []gapEntry, head int) []gapEntry {
	dst := 0
	for i := head; i < len(q); i++ {
		if n.isUnaskedPending(q[i].seq) {
			q[dst] = q[i]
			dst++
		}
	}
	return q[:dst]
}

func (n *NackTracker) pruneGapHead(q []gapEntry, head int) ([]gapEntry, int, gapEntry, bool) {
	for head < len(q) {
		e := q[head]
		if n.isUnaskedPending(e.seq) {
			if head > 256 && head*2 >= len(q) {
				k := copy(q, q[head:])
				q = q[:k]
				head = 0
			}
			return q, head, e, true
		}
		head++
	}
	return q[:0], 0, gapEntry{}, false
}

func (n *NackTracker) pruneGatedHead() (uint64, bool) {
	for len(n.gatedHeap) > 0 {
		s := n.gatedHeap[0]
		if n.isUnaskedPending(s) {
			return s, true
		}
		n.gatedHeap, _ = heapPopUint64(n.gatedHeap)
	}
	return 0, false
}

// NextDeadline returns the earliest time at which Due will emit a NACK (across
// delay expiry, maxDelay expiry, and active legWatch stalls), or false when no
// unasked gaps remain pending.
func (n *NackTracker) NextDeadline() (time.Time, bool) {
	if len(n.pending) == 0 {
		return time.Time{}, false
	}
	var earliest time.Time
	have := false
	consider := func(t time.Time) {
		if !have || t.Before(earliest) {
			earliest, have = t, true
		}
	}

	if e, open := n.pruneRetries(); open {
		consider(e.since.Add(n.retryAfter()))
	}
	if len(n.pending) == len(n.asked) {
		return earliest, have
	}

	var e gapEntry
	var ok bool
	n.delayQueue, n.delayHead, e, ok = n.pruneGapHead(n.delayQueue, n.delayHead)
	if ok {
		consider(e.since.Add(n.floor(n.quick(n.now()))))
	}

	n.maxDelayQueue, n.maxDelayHead, e, ok = n.pruneGapHead(n.maxDelayQueue, n.maxDelayHead)
	if ok {
		consider(e.since.Add(n.maxDelay))
	}

	if minSeq, hasGated := n.pruneGatedHead(); hasGated {
		if d, hasD := n.nextGatedDeadline(minSeq); hasD {
			consider(d)
		}
	}

	return earliest, have
}

// nextGatedDeadline returns when the lowest gate-held sequence can unblock via
// progressGate (either immediately if the gate already moved past minSeq, or
// when a stalled leg drops out of legWatch after maxDelay).
func (n *NackTracker) nextGatedDeadline(minSeq uint64) (time.Time, bool) {
	now := n.now()
	var gate uint64
	haveGate := false
	var earliestStall time.Time
	haveStall := false
	for pathID, seq := range n.legSeq {
		mark, seen := n.legWatch[pathID]
		if seen && mark.seq == seq {
			if now.Sub(mark.since) > n.maxDelay {
				continue
			}
			if seq <= minSeq {
				stallAt := mark.since.Add(n.maxDelay + time.Nanosecond)
				if !haveStall || stallAt.Before(earliestStall) {
					earliestStall, haveStall = stallAt, true
				}
			}
		} else if seq <= minSeq {
			stallAt := now.Add(n.maxDelay + time.Nanosecond)
			if !haveStall || stallAt.Before(earliestStall) {
				earliestStall, haveStall = stallAt, true
			}
		}
		if !haveGate || seq < gate {
			gate, haveGate = seq, true
		}
	}
	if !haveGate || gate > minSeq {
		return now, true
	}
	return earliestStall, haveStall
}

// Due appends sequences that have been missing long enough to be worth asking
// for, and marks them asked. Only drainRetries asks for one again. Returned in
// sequence order, for a deterministic read from callers and tests alike.
//
// THE FORWARD-PROGRESS GATE (#108). A sequence becomes eligible at n.delay
// regardless of the gate; what the gate controls is whether it may be asked
// for THEN, or must wait until n.maxDelay because some leg still in play has
// not yet proven it moved past it. See progressGate.
func (n *NackTracker) Due(out []uint64) []uint64 {
	if len(n.pending) == 0 {
		return out
	}
	now := n.now()
	quick := n.quick(now)
	out = n.drainRetries(now, quick, out)
	if len(n.pending) == len(n.asked) {
		return sortSeqs(out)
	}
	var gate uint64
	haveGate, gateComputed := false, false
	ensureGate := func() {
		if !gateComputed {
			// Once per call, and only once anything has cleared the floor: a
			// quiet bond never reaches this at all.
			gate, haveGate = n.progressGate(now)
			gateComputed = true
		}
	}

	out = n.drainDelayQueue(now, n.floor(quick), ensureGate, &gate, &haveGate, out)
	out = n.drainGatedHeap(now, ensureGate, &gate, &haveGate, out)
	out = n.drainMaxDelayQueue(now, out)

	return sortSeqs(out)
}

func sortSeqs(out []uint64) []uint64 {
	if len(out) > 1 {
		sort.Slice(out, func(i, j int) bool { return out[i] < out[j] })
	}
	return out
}

func (n *NackTracker) drainDelayQueue(
	now time.Time,
	floor time.Duration,
	ensureGate func(),
	gate *uint64,
	haveGate *bool,
	out []uint64,
) []uint64 {
	for n.delayHead < len(n.delayQueue) {
		e := n.delayQueue[n.delayHead]
		if !n.isUnaskedPending(e.seq) {
			n.delayHead++
			continue
		}
		age := now.Sub(e.since)
		if age < floor {
			break
		}
		n.delayHead++
		ensureGate()
		if *haveGate && *gate <= e.seq {
			if age < n.maxDelay {
				// Some leg still in play could genuinely be carrying it.
				// Waiting is free and asking is not.
				n.gatedHeap = heapPushUint64(n.gatedHeap, e.seq)
				n.maxDelayQueue = append(n.maxDelayQueue, e)
				continue
			}
			// Out of time rather than out of doubt: held any longer, an
			// answer would arrive after the reassembler had already given up
			// on the gap, which is a frame bought for nothing.
			n.Capped++
		}
		out = n.ask(e.seq, now, out)
	}
	if n.delayHead == len(n.delayQueue) {
		n.delayQueue = n.delayQueue[:0]
		n.delayHead = 0
	} else if n.delayHead > 256 && n.delayHead*2 >= len(n.delayQueue) {
		k := copy(n.delayQueue, n.delayQueue[n.delayHead:])
		n.delayQueue = n.delayQueue[:k]
		n.delayHead = 0
	}
	return out
}

func (n *NackTracker) drainGatedHeap(
	now time.Time,
	ensureGate func(),
	gate *uint64,
	haveGate *bool,
	out []uint64,
) []uint64 {
	for len(n.gatedHeap) > 0 {
		s := n.gatedHeap[0]
		if !n.isUnaskedPending(s) {
			n.gatedHeap, _ = heapPopUint64(n.gatedHeap)
			continue
		}
		ensureGate()
		if *haveGate && *gate <= s {
			break
		}
		n.gatedHeap, _ = heapPopUint64(n.gatedHeap)
		out = n.ask(s, now, out)
	}
	if len(n.gatedHeap) == 0 {
		n.maxDelayQueue = n.maxDelayQueue[:0]
		n.maxDelayHead = 0
	}
	return out
}

func (n *NackTracker) drainMaxDelayQueue(now time.Time, out []uint64) []uint64 {
	for n.maxDelayHead < len(n.maxDelayQueue) {
		e := n.maxDelayQueue[n.maxDelayHead]
		if !n.isUnaskedPending(e.seq) {
			n.maxDelayHead++
			continue
		}
		if now.Sub(e.since) < n.maxDelay {
			break
		}
		n.maxDelayHead++
		n.Capped++
		out = n.ask(e.seq, now, out)
	}
	if n.maxDelayHead == len(n.maxDelayQueue) {
		n.maxDelayQueue = n.maxDelayQueue[:0]
		n.maxDelayHead = 0
	} else if n.maxDelayHead > 256 && n.maxDelayHead*2 >= len(n.maxDelayQueue) {
		k := copy(n.maxDelayQueue, n.maxDelayQueue[n.maxDelayHead:])
		n.maxDelayQueue = n.maxDelayQueue[:k]
		n.maxDelayHead = 0
	}
	return out
}

// ForgetBefore drops sequences the stream has moved past, so a path dying and
// leaving a permanent hole cannot grow this without bound.
//
// If seq < forgottenBelow, the sequence space has moved backwards (a re-anchor).
// Reset legSeq to the new baseline so legs must re-earn their marks in the new
// space. Reset legWatch timestamps to now so the maxDelay timer starts fresh.
// Stale gaps (pending/asked) are cleared because they belong to the old sequence
// space.
func (n *NackTracker) ForgetBefore(seq uint64) {
	if seq < n.forgottenBelow {
		n.pending = make(map[uint64]time.Time, 256)
		n.asked = make(map[uint64]askRecord, 256)
		n.clearIndexes()
		now := n.now()
		for pathID := range n.legSeq {
			n.legSeq[pathID] = seq
			n.legWatch[pathID] = legMark{seq: seq, since: now}
		}
		n.forgottenBelow = seq
		return
	}
	if len(n.pending) == 0 {
		n.clearIndexes()
		n.forgottenBelow = seq
		return
	}
	if seq == n.forgottenBelow {
		return
	}
	for len(n.seqHeap) > 0 && n.seqHeap[0] < seq {
		var s uint64
		n.seqHeap, s = heapPopUint64(n.seqHeap)
		if _, ok := n.pending[s]; ok {
			delete(n.pending, s)
			delete(n.asked, s)
			n.Abandoned++
		}
	}
	if len(n.pending) == 0 {
		n.clearIndexes()
	}
	n.forgottenBelow = seq
}

// ResetStream forgets everything keyed by sequence number or by leg. Called
// when the peer restarts: its sequence numbers restart at zero, so a per-leg
// mark from the old stream is a number about nothing - left in place it sits
// far above every sequence of the new stream and, because marks only ever
// move forward, would wave every gap through for the rest of the session.
func (n *NackTracker) ResetStream() {
	n.pending = make(map[uint64]time.Time, 256)
	n.asked = make(map[uint64]askRecord, 256)
	n.clearIndexes()
	n.forgottenBelow = 0
	n.legSeq = make(map[uint8]uint64, 4)
	n.legWatch = make(map[uint8]legMark, 4)
}

func (n *NackTracker) Pending() int { return len(n.pending) }

// pushAndTrack feeds one received data frame through r and keeps n in the same
// sequence space. Transport and MultiClientHome both receive data through this
// one path, so a re-anchor inside Push always reaches ForgetBefore, which reads
// the lower nextSeq as a rewind and drops the old space's gaps and leg marks.
func pushAndTrack(r *Reassembler, n *NackTracker, f Frame, out [][]byte) [][]byte {
	return pushAndTrackOwned(r, n, f, out, nil)
}

func pushAndTrackOwned(r *Reassembler, n *NackTracker, f Frame, out [][]byte, owned *[]*[]byte) [][]byte {
	// Pushed first: a number the reassembler refuses must not count as the
	// leg's progress, which only ever goes up.
	implausibleBefore := r.Stats.ImplausibleSeq
	misanchoredBefore := r.misanchoredStreak
	out = r.pushWithOwned(f, out, owned)
	if r.Stats.ImplausibleSeq != implausibleBefore || r.misanchoredStreak > misanchoredBefore {
		return out
	}
	// A resend proves nothing about the leg it arrived on; see Resolve.
	n.Resolve(f.Seq, f.PathID, !f.IsRetransmit())
	if missing := r.MissingSince(nil); len(missing) > 0 {
		n.NoteGap(missing)
	}
	n.ForgetBefore(r.nextSeq)
	return out
}

// pushAndTrackWithWake runs pushAndTrack and reports whether the event-driven
// deadline timer should be woken (a gap opened, a pending NACK was added, or a
// leg's forward-progress mark advanced while gaps remain pending).
func pushAndTrackWithWake(r *Reassembler, n *NackTracker, f Frame, out [][]byte) ([][]byte, bool) {
	return pushAndTrackWithWakeOwned(r, n, f, out, nil)
}

func pushAndTrackWithWakeOwned(r *Reassembler, n *NackTracker, f Frame, out [][]byte, owned *[]*[]byte) ([][]byte, bool) {
	prevBuffered := r.Buffered()
	prevPending := n.Pending()
	var prevLegSeq uint64
	var hadLegSeq bool
	if !f.IsRetransmit() {
		prevLegSeq, hadLegSeq = n.legSeq[f.PathID]
	}
	out = pushAndTrackOwned(r, n, f, out, owned)
	curBuffered := r.Buffered()
	curPending := n.Pending()
	legAdvanced := !f.IsRetransmit() && (!hadLegSeq || n.legSeq[f.PathID] > prevLegSeq)
	needWake := (prevBuffered == 0 && curBuffered > 0) ||
		curPending > prevPending ||
		(legAdvanced && curPending > 0)
	return out, needWake
}

// RetransmitStats mirrors the Python counters.
type RetransmitStats struct {
	Resent       uint64
	Expired      uint64
	Unanswerable uint64
	Refused      uint64
}

type retransmitSlot struct {
	seq     uint64
	payload []byte
	path    uint8
	at      time.Time
	resends int
	active  bool
}

// RetransmitBuffer keeps recently sent payloads so a NACK can be answered.
//
// The answer deliberately goes out on a DIFFERENT path than the original where
// one exists: resending down the link that just lost it turns one loss into
// three.
type RetransmitBuffer struct {
	ttl   time.Duration
	max   int
	slots []retransmitSlot
	head  int
	tail  int
	count int
	items map[uint64]int

	// maxResendsPerSeq mirrors the Python config field of the same name. See
	// MaxResendsPerSeq.
	maxResendsPerSeq int

	Stats RetransmitStats
	now   func() time.Time
}

// MaxResendsPerSeq refuses to answer the same NACK forever, matching the Python
// datapath's `max_resends_per_seq` default of 2.
//
// A path that keeps losing the same sequence is not going to be fixed by a
// fourth copy, and answering endlessly is a data-burn amplifier during exactly
// the conditions that cause loss. It is also the bound on NACK reflection: a
// 17-byte NACK draws up to a 1400-byte reply, so uncapped this answers the same
// sequence forever at 82x amplification. Measured at 82.4x before the cap.
const MaxResendsPerSeq = 2

// DefaultRetransmitTTL and DefaultRetransmitDepth size a sender's retransmit
// ring: how long a sent payload stays answerable, and how many are held. The
// client home keeps one ring per client at the same size (clients.go).
const (
	DefaultRetransmitTTL   = 2 * time.Second
	DefaultRetransmitDepth = 4096
)

func NewRetransmitBuffer(ttl time.Duration, max int) *RetransmitBuffer {
	if max < 0 {
		max = 0
	}
	mapHint := max
	if mapHint > 1024 {
		mapHint = 1024
	}
	return &RetransmitBuffer{
		ttl:              ttl,
		max:              max,
		maxResendsPerSeq: MaxResendsPerSeq,
		slots:            make([]retransmitSlot, max),
		items:            make(map[uint64]int, mapHint),
		now:              time.Now,
	}
}

// Len returns the number of active entries currently held in the buffer.
func (b *RetransmitBuffer) Len() int { return len(b.items) }

func (b *RetransmitBuffer) advanceHead() {
	for b.count > 0 && !b.slots[b.head].active {
		b.slots[b.head].payload = nil
		b.head++
		if b.head >= b.max {
			b.head = 0
		}
		b.count--
	}
}

func (b *RetransmitBuffer) Record(seq uint64, payload []byte, path uint8) {
	if b.max <= 0 {
		return
	}
	if oldIdx, exists := b.items[seq]; exists {
		b.slots[oldIdx].active = false
	}
	if b.count == b.max {
		oldest := &b.slots[b.head]
		if oldest.active {
			delete(b.items, oldest.seq)
			oldest.active = false
			b.Stats.Expired++
		}
		b.head++
		if b.head >= b.max {
			b.head = 0
		}
		b.count--
	}
	slot := &b.slots[b.tail]
	slot.seq = seq
	slot.payload = append(slot.payload[:0], payload...)
	slot.path = path
	slot.at = b.now()
	slot.resends = 0
	slot.active = true
	b.items[seq] = b.tail
	b.tail++
	if b.tail >= b.max {
		b.tail = 0
	}
	b.count++
}

// Sweep evicts all entries whose age has reached or exceeded ttl and clears
// their payload slice references so idle memory can be reclaimed by GC.
// Entries already expired inside OnNack are skipped without double-counting.
func (b *RetransmitBuffer) Sweep() int {
	if b.count == 0 {
		return 0
	}
	now := b.now()
	swept := 0
	for b.count > 0 {
		slot := &b.slots[b.head]
		if !slot.active {
			slot.payload = nil
			b.head++
			if b.head >= b.max {
				b.head = 0
			}
			b.count--
			continue
		}
		if now.Sub(slot.at) < b.ttl {
			break
		}
		delete(b.items, slot.seq)
		slot.active = false
		slot.payload = nil
		b.Stats.Expired++
		swept++
		b.head++
		if b.head >= b.max {
			b.head = 0
		}
		b.count--
	}
	return swept
}

// NextDeadline returns the earliest time at which Sweep will expire an active
// entry, or false when the buffer has no active entries.
func (b *RetransmitBuffer) NextDeadline() (time.Time, bool) {
	b.advanceHead()
	if b.count == 0 {
		return time.Time{}, false
	}
	return b.slots[b.head].at.Add(b.ttl), true
}

// OnNack returns a copy of the payload to resend and the path to AVOID. ok is
// false when the sequence is no longer held, which is normal rather than an
// error: the far end may ask for something that has already aged out.
func (b *RetransmitBuffer) OnNack(seq uint64) (payload []byte, avoid uint8, ok bool) {
	idx, present := b.items[seq]
	if !present {
		b.Stats.Unanswerable++
		return nil, 0, false
	}
	slot := &b.slots[idx]
	if b.now().Sub(slot.at) > b.ttl {
		delete(b.items, seq)
		slot.active = false
		slot.payload = nil
		b.Stats.Expired++
		b.Stats.Unanswerable++
		b.advanceHead()
		return nil, 0, false
	}
	// The port carried the Refused counter but NOT the cap that sets it: this
	// field was declared and never incremented, while Python has refused the
	// third answer since the original implementation. Restoring parity.
	if slot.resends >= b.maxResendsPerSeq {
		b.Stats.Refused++
		return nil, 0, false
	}
	slot.resends++
	b.Stats.Resent++
	cp := make([]byte, len(slot.payload))
	copy(cp, slot.payload)
	return cp, slot.path, true
}
