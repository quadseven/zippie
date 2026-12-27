package zippie

import (
	"slices"
	"sync"
	"time"
)

const (
	// oooBufDefaultCap is the initial capacity of pooled out-of-order payload
	// buffers (covers standard 1500-byte MTU frames with headroom).
	oooBufDefaultCap = 2048
	// oooBufMaxCap bounds the largest buffer returned to oooBufPool so a single
	// jumbo datagram cannot pin oversized backing arrays in the pool.
	oooBufMaxCap = 4096
)

var oooBufPool = sync.Pool{
	New: func() any {
		b := make([]byte, 0, oooBufDefaultCap)
		return &b
	},
}

func acquireOOOBuf(src []byte) ([]byte, *[]byte) {
	if len(src) == 0 {
		return nil, nil
	}
	if len(src) > oooBufMaxCap {
		cp := make([]byte, len(src))
		copy(cp, src)
		return cp, nil
	}
	bp, ok := oooBufPool.Get().(*[]byte)
	if !ok || bp == nil {
		b := make([]byte, 0, oooBufDefaultCap)
		bp = &b
	}
	*bp = append((*bp)[:0], src...)
	return *bp, bp
}

// releasePayloads returns pooled out-of-order payload buffers to oooBufPool
// after delivery completes outside all receive locks, and clears slice slots.
func releasePayloads(owned []*[]byte) {
	for i, bp := range owned {
		if bp != nil {
			if cap(*bp) <= oooBufMaxCap {
				*bp = (*bp)[:0]
				oooBufPool.Put(bp)
			}
			owned[i] = nil
		}
	}
}

// ReassemblerStats mirrors the Python counters so both implementations feed
// the same Datadog series and a mixed fleet stays comparable.
// MaxForwardJump caps how far ahead of the expected sequence a frame may
// claim to be. Generous against real reordering and loss - the reorder buffer
// itself only holds 2048 - and small enough that nothing downstream can be
// sized by a number an attacker chose.
const MaxForwardJump = 65536

// MaxPlausibleOrigin bounds the sequence a stream's FIRST frame may claim.
//
// The origin cannot be bounded tightly - home restarting while travel keeps
// running means travel is legitimately far along - but it can be bounded
// loosely, and it must be, because nextSeq++ in drain OVERFLOWS. A first frame
// claiming 2^64-1 is delivered, nextSeq wraps to zero, and GapDepth then
// reports 2^64-1 while MissingSince manufactures 65536 phantom missing
// sequences: the NACK storm again, from one datagram.
//
// 2^48 is ~9 years of continuous sending at a million packets a second, so no
// honest peer reaches it, and it leaves 2^16 times more headroom than could
// ever be consumed before the epoch changes. Found by fuzzing, not by review.
const MaxPlausibleOrigin = 1 << 48

// maxMisanchoredStreak is how many consecutive frames must arrive absurdly far
// BELOW the anchor before the stream concludes the anchor itself is wrong and
// re-anchors. High enough that a stray packet cannot move a healthy stream, low
// enough that a wedge clears in milliseconds on a carrying tunnel.
const maxMisanchoredStreak = 32

// reanchorDepth is how far below the anchor counts as absurd: twice the reorder
// buffer, so a stream that lost its place finds it again within a few dozen
// frames (#877).
const reanchorDepth = 4096

type ReassemblerStats struct {
	Delivered        uint64
	DeliveredBytes   uint64
	DuplicatesDropped uint64
	TooLateDropped   uint64
	// Overtaken counts small packets handed up while an older one was missing.
	Overtaken uint64
	GapsAbandoned    uint64
	LostEstimate     uint64
	StreamRestarts   uint64
	ImplausibleSeq   uint64
	// Reanchors counts streams that had to recover from a bogus origin. In
	// steady state this is zero; anything else means someone is injecting, or
	// the peer restarted in a way the epoch gate did not catch.
	Reanchors uint64
}

type buffered struct {
	payload []byte
	early   bool // already handed up; only its place is held
	bp      *[]byte
	arrived time.Time
}

type arrivalEntry struct {
	seq     uint64
	arrived time.Time
}

// Reassembler dedupes duplicates and restores order, with a bounded stall.
//
// Two failure modes to balance, both of which look like a broken connection to
// the user. Release too eagerly and out-of-order packets are handed up as
// loss, which TCP reads as congestion and answers by slowing down; on a bond
// whose paths differ by ~60ms that would be constant. Hold too long and every
// packet behind a lost one waits for the deadline, which on a call is audible.
//
// So: hold a gap only until reorderDeadline, then declare it lost and move on.
// Late beats never, but a stall beats neither.
type Reassembler struct {
	reorderDeadline time.Duration
	maxBuffered     int
	dedupeWindow    int
	// A packet up to this size is handed up on arrival, whatever is still
	// missing before it: acknowledgements, pings, name lookups and voice took the
	// slowest leg's delay behind bulk they had nothing to do with. The tunnel
	// inside takes packets out of order. Zero holds every packet.
	overtakeMaxBytes int
	// #648. Set by the transport on every received frame and every tick: with
	// exactly one leg carrying, a gap is a loss rather than a slow leg, so every
	// packet that arrives behind one is handed up at once and leaves a marker
	// where it was.
	deliverAtOnce bool
	// Whether a packet may be sitting in the buffer with its payload still
	// held. Only then does a tick have anything to release, so the scan below
	// costs nothing while markers are all that is left.
	heldMayExist bool

	nextSeq    uint64
	haveStream bool
	buf        map[uint64]buffered

	// Lazy-deleted arrival FIFO and sequence min-heap for O(1) oldest-arrival
	// checks in Tick/NextDeadline and O(log N) forceSkip without scanning buf.
	// Both are skipped on the in-order fast path and cleared when buf empties.
	arrivalQueue []arrivalEntry
	arrivalHead  int
	seqHeap      []uint64

	// Dedupe ring. A map plus a fixed-capacity circular ring of insertion order,
	// bounded so a long session cannot grow without limit or reallocate on wrap.
	// The window is far larger than any realistic reorder depth, so evicting the
	// oldest cannot cause a false "new".
	seen     map[uint64]struct{}
	seenRing []uint64
	seenHead int

	// Gap bookkeeping, kept incrementally. The Python version recomputed the
	// missing set on every packet, which was O(gap depth) per packet and
	// throttled the tunnel (#2169). A sequence only needs looking at once.
	gapHighWater uint64
	gapScannedTo uint64
	haveHighWater bool

	// Consecutive frames seen absurdly far below the anchor. See Push.
	misanchoredStreak int

	Stats ReassemblerStats
	now   func() time.Time
}

func NewReassembler(reorderDeadline time.Duration) *Reassembler {
	return &Reassembler{
		reorderDeadline: reorderDeadline,
		maxBuffered:     2048,
		dedupeWindow:    8192,
		buf:             make(map[uint64]buffered, 256),
		arrivalQueue:    make([]arrivalEntry, 0, 256),
		seqHeap:         make([]uint64, 0, 256),
		seen:            make(map[uint64]struct{}, 8192),
		seenRing:        make([]uint64, 0, 8192),
		now:             time.Now,
	}
}

// remember reports whether seq is new.
func (r *Reassembler) remember(seq uint64) bool {
	if _, dup := r.seen[seq]; dup {
		return false
	}
	r.seen[seq] = struct{}{}
	if r.dedupeWindow <= 0 {
		return true
	}
	if len(r.seenRing) < r.dedupeWindow {
		r.seenRing = append(r.seenRing, seq)
		return true
	}
	drop := r.seenRing[r.seenHead]
	r.seenRing[r.seenHead] = seq
	r.seenHead++
	if r.seenHead >= len(r.seenRing) {
		r.seenHead = 0
	}
	delete(r.seen, drop)
	return true
}

func (r *Reassembler) clearBufIndexes() {
	r.arrivalQueue = r.arrivalQueue[:0]
	r.arrivalHead = 0
	r.seqHeap = r.seqHeap[:0]
}

func (r *Reassembler) releaseAllBuffered(owned *[]*[]byte) {
	for _, b := range r.buf {
		if b.bp == nil {
			continue
		}
		if owned != nil {
			*owned = append(*owned, b.bp)
		} else if cap(*b.bp) <= oooBufMaxCap {
			*b.bp = (*b.bp)[:0]
			oooBufPool.Put(b.bp)
		}
	}
}

// ResetStream forgets everything so the next frame starts a new stream. Called
// when the peer's epoch changes, i.e. the sender restarted: its sequence
// numbers restart at zero and would otherwise all look already-handled, which
// wedges the stream permanently.
func (r *Reassembler) ResetStream() {
	r.resetStreamWithOwned(nil)
}

func (r *Reassembler) resetStreamWithOwned(owned *[]*[]byte) {
	r.releaseAllBuffered(owned)
	clear(r.buf)
	r.clearBufIndexes()
	r.seen = make(map[uint64]struct{}, 8192)
	r.seenRing = r.seenRing[:0]
	r.seenHead = 0
	r.haveStream = false
	r.nextSeq = 0
	r.gapHighWater, r.gapScannedTo, r.haveHighWater = 0, 0, false
	r.misanchoredStreak = 0
	r.Stats.StreamRestarts++
}

// reanchorTo moves a mis-anchored stream onto the sequence the peer is actually
// sending. Everything buffered against the bogus anchor is discarded: it was
// either the injected frame itself or was queued against a sequence space that
// no longer applies, and carrying it forward would deliver an attacker's payload
// interleaved into honest traffic.
//
// This recovers the WEDGE. It does not stop the injected frame that caused it
// from having been delivered once - nothing here can, because the frames carry
// no authentication. That is what the keyed MAC in #2172 is for.
func (r *Reassembler) reanchorTo(seq uint64, owned *[]*[]byte) {
	r.releaseAllBuffered(owned)
	clear(r.buf)
	r.clearBufIndexes()
	r.nextSeq = seq
	r.gapHighWater, r.gapScannedTo, r.haveHighWater = seq, seq, true
	r.misanchoredStreak = 0
	r.Stats.Reanchors++
}

// Push feeds one received frame and appends any payloads that are now ready to
// deliver, in order, to out. Returning through a caller-owned slice keeps the
// steady state allocation-free.
//
// In-order payloads alias f.Payload to avoid copying on the common path; callers
// must consume or copy returned slices before reusing the input read buffer.
// Out-of-order payloads are copied into r.buf so they remain valid across buffer
// reuse.
func (r *Reassembler) Push(f Frame, out [][]byte) [][]byte {
	return r.pushWithOwned(f, out, nil)
}

func (r *Reassembler) pushWithOwned(f Frame, out [][]byte, owned *[]*[]byte) [][]byte {
	if f.IsKeepalive() {
		return out
	}
	if _, dup := r.seen[f.Seq]; dup {
		r.Stats.DuplicatesDropped++
		return out
	}

	if !r.haveStream {
		// The first frame of a stream establishes the origin, and it CANNOT be
		// bounded here. Home restarting while travel keeps running means travel's
		// sequence is legitimately wherever it had got to - 500,000 is ordinary -
		// so rejecting a high first sequence would wedge every honest restart,
		// which is worse than the attack it prevents. The stream self-heals
		// below instead.
		//
		// It is bounded LOOSELY though, because nextSeq++ overflows: see
		// MaxPlausibleOrigin. That bound is far above any honest peer and far
		// below the wrap.
		if f.Seq > MaxPlausibleOrigin {
			r.Stats.ImplausibleSeq++
			return out
		}
		r.haveStream = true
		r.nextSeq = f.Seq
	} else if f.Seq < r.nextSeq {
		r.Stats.TooLateDropped++
		// Ordinary late frames - the ones that arrive after forceSkip gave up on
		// their gap - are close below nextSeq and are simply dropped, exactly as
		// before. But a frame astronomically below the anchor means the ANCHOR is
		// wrong, not the frame: one unauthenticated datagram claiming seq 2^62 as
		// the first frame of a stream sets nextSeq there, and every honest frame
		// afterwards is silently "too late" forever. transport.go reaches this
		// whenever an unknown epoch arrives on a stream idle for
		// epochTakeoverIdle, because the frame that triggers ResetStream is then
		// the first frame of the new stream.
		//
		// Requiring a sustained streak keeps a single stray packet from moving the
		// anchor, so this cannot itself be used to drag the stream around.
		if r.nextSeq-f.Seq > reanchorDepth {
			r.misanchoredStreak++
			if r.misanchoredStreak < maxMisanchoredStreak {
				return out
			}
			r.reanchorTo(f.Seq, owned)
		} else {
			return out
		}
	} else if f.Seq-r.nextSeq > MaxForwardJump {
		// A sequence implausibly far ahead is either corruption or an attacker
		// choosing the number. Accepting it sets the gap high-water mark to an
		// arbitrary value, and every downstream consumer - the missing scan,
		// the NACK list - is then sized by whatever the sender picked. A frame
		// with seq 2^40 made the gap scan run for years. Bound it here, once,
		// rather than defending in each consumer.
		r.Stats.ImplausibleSeq++
		return out
	}
	r.misanchoredStreak = 0
	// Recorded only once the frame has passed the plausibility checks, so a
	// peer sending junk sequences cannot evict real entries from the ring.
	r.remember(f.Seq)

	if !r.haveHighWater || f.Seq > r.gapHighWater {
		r.gapHighWater, r.haveHighWater = f.Seq, true
	}

	// In-order fast path: deliver directly without copying, touching buf,
	// arrivalQueue, seqHeap, or reading the clock.
	if f.Seq == r.nextSeq {
		out = append(out, f.Payload)
		r.nextSeq++
		r.Stats.Delivered++
		r.Stats.DeliveredBytes += uint64(len(f.Payload))
		if len(r.buf) > 0 {
			out = r.drainWithOwned(out, owned)
		}
		return out
	}

	arrived := r.now()
	if r.deliverAtOnce || (r.overtakeMaxBytes > 0 && (len(f.Payload) <= r.overtakeMaxBytes || f.Flags&FlagFirst != 0)) {
		// The place stays filled, so the gap in front is still asked for and
		// still given up at the deadline.
		r.buf[f.Seq] = buffered{early: true, arrived: arrived}
		out = append(out, f.Payload)
		r.Stats.Overtaken++
		r.Stats.Delivered++
		r.Stats.DeliveredBytes += uint64(len(f.Payload))
	} else {
		// Copied because f.Payload aliases the caller's read buffer, which is
		// reused for the next datagram.
		cp, bp := acquireOOOBuf(f.Payload)
		r.buf[f.Seq] = buffered{payload: cp, bp: bp, arrived: arrived}
		r.heldMayExist = true
	}
	r.arrivalQueue = append(r.arrivalQueue, arrivalEntry{seq: f.Seq, arrived: arrived})
	r.seqHeap = heapPushUint64(r.seqHeap, f.Seq)
	r.maybeCompactIndexes()

	if len(r.buf) > r.maxBuffered {
		r.forceSkip()
		return r.drainWithOwned(out, owned)
	}
	return out
}

// releaseHeld hands up every packet still held behind a gap, in sequence order,
// and leaves a marker where each one was: the gap in front is still asked for
// and still given up at the deadline.
func (r *Reassembler) releaseHeld(out [][]byte, owned *[]*[]byte) [][]byte {
	seqs := make([]uint64, 0, len(r.buf))
	for seq, b := range r.buf {
		if !b.early {
			seqs = append(seqs, seq)
		}
	}
	slices.Sort(seqs)
	for _, seq := range seqs {
		b := r.buf[seq]
		r.buf[seq] = buffered{early: true, arrived: b.arrived}
		out = append(out, b.payload)
		if owned != nil && b.bp != nil {
			*owned = append(*owned, b.bp)
		}
		r.Stats.Overtaken++
		r.Stats.Delivered++
		r.Stats.DeliveredBytes += uint64(len(b.payload))
	}
	return out
}

func (r *Reassembler) drainWithOwned(out [][]byte, owned *[]*[]byte) [][]byte {
	for {
		b, ok := r.buf[r.nextSeq]
		if !ok {
			if len(r.buf) == 0 {
				r.clearBufIndexes()
			}
			return out
		}
		delete(r.buf, r.nextSeq)
		if b.early {
			r.nextSeq++
			continue
		}
		out = append(out, b.payload)
		if owned != nil && b.bp != nil {
			*owned = append(*owned, b.bp)
			b.bp = nil
		}
		r.nextSeq++
		r.Stats.Delivered++
		r.Stats.DeliveredBytes += uint64(len(b.payload))
	}
}

// maybeCompactIndexes keeps lazy-deleted entries bounded by ~2*maxBuffered
// even if buf stays non-empty across long periods of out-of-order churn.
func (r *Reassembler) maybeCompactIndexes() {
	live := len(r.buf)
	if len(r.arrivalQueue)-r.arrivalHead > 2*live && len(r.arrivalQueue) > 256 {
		dst := 0
		for i := r.arrivalHead; i < len(r.arrivalQueue); i++ {
			e := r.arrivalQueue[i]
			if _, ok := r.buf[e.seq]; ok {
				r.arrivalQueue[dst] = e
				dst++
			}
		}
		r.arrivalQueue = r.arrivalQueue[:dst]
		r.arrivalHead = 0
	}
	if len(r.seqHeap) > 2*live && len(r.seqHeap) > 256 {
		dst := 0
		for _, s := range r.seqHeap {
			if _, ok := r.buf[s]; ok {
				r.seqHeap[dst] = s
				dst++
			}
		}
		r.seqHeap = r.seqHeap[:dst]
		heapifyUint64(r.seqHeap)
	}
}

// oldestArrival returns the arrival time of the oldest buffered packet in O(1)
// amortized time by lazily advancing past already-delivered entries.
func (r *Reassembler) oldestArrival() (time.Time, bool) {
	for r.arrivalHead < len(r.arrivalQueue) {
		e := r.arrivalQueue[r.arrivalHead]
		if _, ok := r.buf[e.seq]; ok {
			if r.arrivalHead > 256 && r.arrivalHead*2 >= len(r.arrivalQueue) {
				n := copy(r.arrivalQueue, r.arrivalQueue[r.arrivalHead:])
				r.arrivalQueue = r.arrivalQueue[:n]
				r.arrivalHead = 0
			}
			return e.arrived, true
		}
		r.arrivalHead++
	}
	r.arrivalQueue = r.arrivalQueue[:0]
	r.arrivalHead = 0
	return time.Time{}, false
}

// NextDeadline returns the earliest time at which Tick will abandon a buffered
// gap, or false when no packets are buffered.
func (r *Reassembler) NextDeadline() (time.Time, bool) {
	if !r.haveStream || len(r.buf) == 0 {
		return time.Time{}, false
	}
	oldest, ok := r.oldestArrival()
	if !ok {
		return time.Time{}, false
	}
	return oldest.Add(r.reorderDeadline), true
}

// forceSkip gives up on the oldest missing sequence rather than growing
// without bound. Overflow means the gap is not going to close.
func (r *Reassembler) forceSkip() {
	if len(r.buf) == 0 {
		return
	}
	var lowest uint64
	found := false
	for len(r.seqHeap) > 0 {
		var s uint64
		r.seqHeap, s = heapPopUint64(r.seqHeap)
		if _, ok := r.buf[s]; ok {
			lowest, found = s, true
			break
		}
	}
	if !found {
		return
	}
	r.Stats.GapsAbandoned++
	if lowest > r.nextSeq {
		r.Stats.LostEstimate += lowest - r.nextSeq
	}
	r.nextSeq = lowest
}

// maxExpiredSeq returns the highest buffered sequence whose arrival time has
// reached or exceeded reorderDeadline, or false when no entry has expired.
// Walks arrivalQueue in FIFO arrival order so the common non-expired case is
// O(1) amortized with zero allocations.
func (r *Reassembler) maxExpiredSeq(now time.Time) (uint64, bool) {
	var maxSeq uint64
	found := false
	for r.arrivalHead < len(r.arrivalQueue) {
		e := r.arrivalQueue[r.arrivalHead]
		if _, ok := r.buf[e.seq]; !ok {
			r.arrivalHead++
			continue
		}
		if now.Sub(e.arrived) < r.reorderDeadline {
			if r.arrivalHead > 256 && r.arrivalHead*2 >= len(r.arrivalQueue) {
				n := copy(r.arrivalQueue, r.arrivalQueue[r.arrivalHead:])
				r.arrivalQueue = r.arrivalQueue[:n]
				r.arrivalHead = 0
			}
			break
		}
		if !found || e.seq > maxSeq {
			maxSeq = e.seq
			found = true
		}
		r.arrivalHead++
	}
	if r.arrivalHead >= len(r.arrivalQueue) {
		r.arrivalQueue = r.arrivalQueue[:0]
		r.arrivalHead = 0
	}
	return maxSeq, found
}

// Tick releases packets stuck behind any gap that has outlived the deadline.
// Without it a lost packet stalls the stream forever whenever no further
// packet arrives to trigger Push.
func (r *Reassembler) Tick(out [][]byte) [][]byte {
	return r.tickWithOwned(out, nil)
}

func (r *Reassembler) tickWithOwned(out [][]byte, owned *[]*[]byte) [][]byte {
	if !r.haveStream || len(r.buf) == 0 {
		return out
	}
	if r.deliverAtOnce && r.heldMayExist {
		// One leg is carrying now, so nothing held waits for the deadline.
		r.heldMayExist = false
		out = r.releaseHeld(out, owned)
	}
	maxExpired, hasExpired := r.maxExpiredSeq(r.now())
	if !hasExpired {
		return out
	}
	for len(r.seqHeap) > 0 && r.seqHeap[0] <= maxExpired {
		var s uint64
		r.seqHeap, s = heapPopUint64(r.seqHeap)
		if s < r.nextSeq {
			continue
		}
		if _, ok := r.buf[s]; !ok {
			continue
		}
		if s > r.nextSeq {
			r.Stats.GapsAbandoned++
			r.Stats.LostEstimate += s - r.nextSeq
			r.nextSeq = s
		}
		out = r.drainWithOwned(out, owned)
	}
	return out
}

// GapDepth is how far the highest seen sequence runs ahead of the next one
// owed. Zero means the stream is in order; a large value means delivery is
// blocked behind something missing. Nothing was measuring this when the
// tunnel quietly capped itself (#2169).
func (r *Reassembler) GapDepth() uint64 {
	if !r.haveStream || !r.haveHighWater || r.gapHighWater < r.nextSeq {
		return 0
	}
	d := r.gapHighWater - r.nextSeq
	// Second guard, same reasoning as the one in MissingSince: this value leaves
	// the process as a gauge, and Push already refuses to let a sender set it,
	// so anything above the cap means an invariant broke rather than that the
	// gap is real. Report the cap instead of a number off the wire.
	if d > MaxForwardJump {
		return MaxForwardJump
	}
	return d
}

func (r *Reassembler) Buffered() int { return len(r.buf) }

// MissingSince appends sequences known to be missing to out, walking only the
// strip that has never been scanned. Amortised O(1) per packet: gaps open at
// the top as higher sequences arrive and close at the bottom as nextSeq
// advances, and a filled gap is handled by NackTracker.Resolve on arrival.
func (r *Reassembler) MissingSince(out []uint64) []uint64 {
	if !r.haveStream || !r.haveHighWater {
		return out
	}
	if r.gapScannedTo < r.nextSeq {
		r.gapScannedTo = r.nextSeq
	}
	end := r.gapHighWater
	// ORDER BEFORE ARITHMETIC. These are uint64, so when the stream has caught
	// up and nextSeq has advanced PAST the high-water mark, end-gapScannedTo
	// underflows to something astronomical, the cap below fires, and the scan
	// invents 65536 missing sequences per call forever. That storm is what the
	// end-to-end test caught: 458,746 NACKs generated for 8 received packets.
	// Unit tests never saw it because none of them let nextSeq overtake the
	// high-water mark.
	if end <= r.gapScannedTo {
		return out
	}
	// Bounded even though Push rejects implausible jumps: this is the loop
	// that actually burned CPU, and a second guard costs one comparison.
	if end-r.gapScannedTo > MaxForwardJump {
		end = r.gapScannedTo + MaxForwardJump
	}
	for s := r.gapScannedTo; s < end; s++ {
		if _, present := r.buf[s]; !present {
			out = append(out, s)
		}
	}
	if end > r.gapScannedTo {
		r.gapScannedTo = end
	}
	return out
}
