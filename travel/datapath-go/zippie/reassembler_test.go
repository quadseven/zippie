package zippie

import (
	"bytes"
	"fmt"
	"net/netip"
	"sync"
	"testing"
	"time"
)

func push(r *Reassembler, seq uint64, payload string) [][]byte {
	return r.Push(Frame{Seq: seq, Payload: []byte(payload), Epoch: 1}, nil)
}

func TestDeliversInOrder(t *testing.T) {
	t.Parallel()
	r := NewReassembler(150 * time.Millisecond)
	if got := push(r, 0, "a"); len(got) != 1 || string(got[0]) != "a" {
		t.Fatalf("first packet should deliver immediately, got %q", got)
	}
	if got := push(r, 1, "b"); len(got) != 1 || string(got[0]) != "b" {
		t.Fatalf("in-order packet should deliver, got %q", got)
	}
}

func TestOutOfOrderIsHeldThenReleasedTogether(t *testing.T) {
	t.Parallel()
	r := NewReassembler(150 * time.Millisecond)
	push(r, 0, "a")
	if got := push(r, 2, "c"); len(got) != 0 {
		t.Fatalf("seq 2 must wait for seq 1, got %q", got)
	}
	got := push(r, 1, "b")
	if len(got) != 2 || string(got[0]) != "b" || string(got[1]) != "c" {
		t.Fatalf("filling the gap should release both in order, got %q", got)
	}
}

func TestDuplicatesAreDropped(t *testing.T) {
	t.Parallel()
	r := NewReassembler(150 * time.Millisecond)
	push(r, 0, "a")
	push(r, 1, "b")
	if got := push(r, 1, "b"); len(got) != 0 {
		t.Fatal("a duplicate must not be delivered twice")
	}
	if r.Stats.DuplicatesDropped != 1 {
		t.Fatalf("DuplicatesDropped = %d, want 1", r.Stats.DuplicatesDropped)
	}
}

func TestLatePacketIsDroppedNotDeliveredOutOfOrder(t *testing.T) {
	t.Parallel()
	r := NewReassembler(150 * time.Millisecond)
	push(r, 5, "f")
	push(r, 6, "g")
	if got := push(r, 3, "d"); len(got) != 0 {
		t.Fatal("a packet older than the stream position must not be delivered")
	}
	if r.Stats.TooLateDropped != 1 {
		t.Fatalf("TooLateDropped = %d, want 1", r.Stats.TooLateDropped)
	}
}

func TestGapIsAbandonedAfterTheDeadline(t *testing.T) {
	t.Parallel()
	// A lost packet must not stall the stream forever when nothing further
	// arrives to trigger Push. Late beats never, but a stall beats neither.
	r := NewReassembler(10 * time.Millisecond)
	push(r, 0, "a")
	push(r, 2, "c")
	if got := r.Tick(nil); len(got) != 0 {
		t.Fatal("must not abandon the gap before the deadline")
	}
	time.Sleep(20 * time.Millisecond)
	got := r.Tick(nil)
	if len(got) != 1 || string(got[0]) != "c" {
		t.Fatalf("after the deadline the held packet must be released, got %q", got)
	}
	if r.Stats.GapsAbandoned != 1 || r.Stats.LostEstimate != 1 {
		t.Fatalf("gap accounting wrong: abandoned=%d lost=%d",
			r.Stats.GapsAbandoned, r.Stats.LostEstimate)
	}
}

func TestPeerRestartResetsTheStream(t *testing.T) {
	t.Parallel()
	// Sequence numbers restart at zero when the sender restarts. Without a
	// reset every frame looks already-handled and the stream wedges forever.
	r := NewReassembler(150 * time.Millisecond)
	push(r, 100, "x")
	push(r, 101, "y")
	r.ResetStream()
	if got := push(r, 0, "fresh"); len(got) != 1 || string(got[0]) != "fresh" {
		t.Fatalf("a restarted peer must be able to deliver again, got %q", got)
	}
	if r.Stats.StreamRestarts != 1 {
		t.Fatalf("StreamRestarts = %d, want 1", r.Stats.StreamRestarts)
	}
}

func TestKeepalivesNeverReachTheStream(t *testing.T) {
	t.Parallel()
	// Keepalives bypass the reassembler entirely. Treating one as payload
	// would corrupt the sequence space, and treating payload as liveness is
	// how per-leg health looked perfect while nothing was carried.
	r := NewReassembler(150 * time.Millisecond)
	out := r.Push(Frame{Seq: 0, Flags: FlagKeepalive, Epoch: 1}, nil)
	if len(out) != 0 || r.Stats.Delivered != 0 {
		t.Fatal("a keepalive must not be delivered as payload")
	}
}

func TestDeliveredBytesIsCounted(t *testing.T) {
	t.Parallel()
	// Counts alone cannot distinguish a handshake exchange from real traffic;
	// the route gate keys on volume (#2161).
	r := NewReassembler(150 * time.Millisecond)
	push(r, 0, "12345")
	if r.Stats.DeliveredBytes != 5 {
		t.Fatalf("DeliveredBytes = %d, want 5", r.Stats.DeliveredBytes)
	}
}

func TestGapDepthIsVisible(t *testing.T) {
	t.Parallel()
	r := NewReassembler(150 * time.Millisecond)
	if r.GapDepth() != 0 {
		t.Fatal("no stream yet means no gap")
	}
	push(r, 0, "a")
	push(r, 500, "z")
	if d := r.GapDepth(); d == 0 {
		t.Fatalf("an open gap must be visible as a number, got %d", d)
	}
}

// THE REGRESSION THAT MOTIVATED THE PORT. Noticing gaps must not get more
// expensive as the gap deepens; the Python version was O(gap depth) per packet
// and throttled the tunnel to ~5 Mbit/s (#2169).
func TestMissingScanDoesNotRescanWhatItAlreadySaw(t *testing.T) {
	t.Parallel()
	r := NewReassembler(150 * time.Millisecond)
	push(r, 0, "a")
	for i := uint64(1); i <= 50; i++ {
		push(r, 200+i, "x")
	}
	first := r.MissingSince(nil)
	if len(first) == 0 {
		t.Fatal("gaps must actually be noticed")
	}
	second := r.MissingSince(nil)
	if len(second) != 0 {
		t.Fatalf("already-scanned sequences were reported again: %d", len(second))
	}
}

func TestReassemblerNextDeadlineAndIndexLifecycle(t *testing.T) {
	t.Parallel()
	now := time.Unix(1000, 0)
	r := NewReassembler(150 * time.Millisecond)
	r.now = func() time.Time { return now }

	if _, ok := r.NextDeadline(); ok {
		t.Fatal("empty reassembler must have no deadline")
	}

	// In-order fast path skips buf and indexes.
	push(r, 0, "a")
	push(r, 1, "b")
	if _, ok := r.NextDeadline(); ok {
		t.Fatal("in-order stream must have no deadline")
	}
	if len(r.arrivalQueue) != 0 || len(r.seqHeap) != 0 {
		t.Fatalf("in-order fast path populated indexes: arrivalQueue=%d seqHeap=%d",
			len(r.arrivalQueue), len(r.seqHeap))
	}

	// Out-of-order frames open gaps at seq 2 and seq 4.
	t0 := now
	push(r, 3, "d")
	now = now.Add(30 * time.Millisecond)
	t1 := now
	push(r, 5, "f")

	dl, ok := r.NextDeadline()
	if !ok || !dl.Equal(t0.Add(150*time.Millisecond)) {
		t.Fatalf("NextDeadline = (%v, %v), want (%v, true)", dl, ok, t0.Add(150*time.Millisecond))
	}

	// Filling seq 2 drains 2 and 3, leaving only seq 5 (arrived at t1).
	got := push(r, 2, "c")
	if len(got) != 2 || string(got[0]) != "c" || string(got[1]) != "d" {
		t.Fatalf("filling seq 2 delivered %q, want [c d]", got)
	}
	dl, ok = r.NextDeadline()
	if !ok || !dl.Equal(t1.Add(150*time.Millisecond)) {
		t.Fatalf("NextDeadline after partial drain = (%v, %v), want (%v, true)", dl, ok, t1.Add(150*time.Millisecond))
	}

	// Filling seq 4 drains 4 and 5 and clears indexes.
	got = push(r, 4, "e")
	if len(got) != 2 || string(got[0]) != "e" || string(got[1]) != "f" {
		t.Fatalf("filling seq 4 delivered %q, want [e f]", got)
	}
	if _, ok := r.NextDeadline(); ok {
		t.Fatal("drained reassembler must have no deadline")
	}
	if len(r.arrivalQueue) != 0 || len(r.seqHeap) != 0 {
		t.Fatalf("drained reassembler left indexes: arrivalQueue=%d seqHeap=%d",
			len(r.arrivalQueue), len(r.seqHeap))
	}

	// ResetStream clears indexes.
	push(r, 10, "k")
	r.ResetStream()
	if len(r.arrivalQueue) != 0 || len(r.seqHeap) != 0 {
		t.Fatalf("ResetStream left indexes: arrivalQueue=%d seqHeap=%d",
			len(r.arrivalQueue), len(r.seqHeap))
	}
}

func assertGapStats(t *testing.T, r *Reassembler, wantAbandoned, wantLost uint64) {
	t.Helper()
	if r.Stats.GapsAbandoned != wantAbandoned || r.Stats.LostEstimate != wantLost {
		t.Fatalf("gap stats = (abandoned=%d, lost=%d), want (%d, %d)",
			r.Stats.GapsAbandoned, r.Stats.LostEstimate, wantAbandoned, wantLost)
	}
}

func assertBuffered(t *testing.T, r *Reassembler, want int) {
	t.Helper()
	if got := r.Buffered(); got != want {
		t.Fatalf("Buffered() = %d, want %d", got, want)
	}
}

func assertPayloads(t *testing.T, got [][]byte, want ...string) {
	t.Helper()
	if len(got) != len(want) {
		t.Fatalf("delivered %d packets (%q), want %d (%q)", len(got), got, len(want), want)
	}
	for i, w := range want {
		if string(got[i]) != w {
			t.Fatalf("payload[%d] = %q, want %q", i, got[i], w)
		}
	}
}

func assertPushLen(t *testing.T, r *Reassembler, seq uint64, payload string, want int) {
	t.Helper()
	if got := push(r, seq, payload); len(got) != want {
		t.Fatalf("push(seq=%d) delivered %d packets, want %d", seq, len(got), want)
	}
}

func TestTickDrainsMultipleExpiredGapsAndKeepsFreshGaps(t *testing.T) {
	t.Parallel()
	now := time.Unix(100, 0)
	r := NewReassembler(50 * time.Millisecond)
	r.now = func() time.Time { return now }

	// Anchor stream at seq 0.
	assertPushLen(t, r, 0, "p0", 1)

	// Burst loss: seq 1..3 missing, then seq 4 arrives.
	assertPushLen(t, r, 4, "p4", 0)

	// 20 interleaved single-packet gaps: odd seqs 5, 7, ..., 43 missing;
	// even seqs 6, 8, ..., 44 arrive at t=0.
	for seq := uint64(6); seq <= 44; seq += 2 {
		assertPushLen(t, r, seq, "even", 0)
	}

	// Contiguous tail after the last expired gap: seq 45 and 46 at t=0.
	assertPushLen(t, r, 45, "p45", 0)
	assertPushLen(t, r, 46, "p46", 0)

	// Advance 40 ms and add two fresh gaps (missing 47 and 49) that must NOT expire at t=60 ms.
	now = now.Add(40 * time.Millisecond)
	assertPushLen(t, r, 48, "p48", 0)
	assertPushLen(t, r, 50, "p50", 0)

	// Advance to t=60 ms (>50 ms for t=0 packets, 20 ms < 50 ms for t=40 ms packets).
	now = now.Add(20 * time.Millisecond)
	got := r.Tick(nil)

	// Expect seq 4, twenty even seqs (6..44), plus 45 and 46 = 23 payloads delivered in one tick.
	if len(got) != 23 {
		t.Fatalf("Tick drained %d packets, want 23", len(got))
	}
	if string(got[0]) != "p4" || string(got[21]) != "p45" || string(got[22]) != "p46" {
		t.Fatalf("unexpected boundary payloads: first=%q, last2=%q,%q", got[0], got[21], got[22])
	}
	// 1 burst gap (1..3 = 3 lost) + 20 interleaved gaps (20 lost) = 21 gaps, 23 lost.
	assertGapStats(t, r, 21, 23)
	// Fresh packets 48 and 50 must remain buffered until their own deadline elapses.
	assertBuffered(t, r, 2)

	// Advance another 35 ms (t=95 ms; t=40 ms packets are now 55 ms old > 50 ms deadline).
	now = now.Add(35 * time.Millisecond)
	assertPayloads(t, r.Tick(nil), "p48", "p50")
	assertBuffered(t, r, 0)
	assertGapStats(t, r, 23, 25)
}

func TestTickOutOfOrderArrivalAndContiguousTailPastMaxExpired(t *testing.T) {
	t.Parallel()
	now := time.Unix(200, 0)
	r := NewReassembler(50 * time.Millisecond)
	r.now = func() time.Time { return now }

	assertPushLen(t, r, 0, "p0", 1)
	// Higher seq 4 arrives early at t=0.
	assertPushLen(t, r, 4, "p4", 0)

	// At t=40 ms, lower seq 2 arrives, plus seq 5 contiguous after seq 4,
	// and fresh gap (missing 6) with seq 7.
	now = now.Add(40 * time.Millisecond)
	assertPushLen(t, r, 2, "p2", 0)
	assertPushLen(t, r, 5, "p5", 0)
	assertPushLen(t, r, 7, "p7", 0)

	// At t=60 ms, only seq 4 is expired (60 ms >= 50 ms).
	// seq 2 must be drained ahead of seq 4 so seq 4 is not stuck behind gap 1,
	// and seq 5 drains as part of the contiguous run starting at seq 4,
	// while fresh seq 7 stays buffered behind missing seq 6.
	now = now.Add(20 * time.Millisecond)
	assertPayloads(t, r.Tick(nil), "p2", "p4", "p5")
	assertGapStats(t, r, 2, 2) // missing seq 1 and seq 3
	assertBuffered(t, r, 1)

	// At t=95 ms, seq 7 expires too.
	now = now.Add(35 * time.Millisecond)
	assertPayloads(t, r.Tick(nil), "p7")
	assertGapStats(t, r, 3, 3)
	assertBuffered(t, r, 0)
}

func TestTransportTickForgetsAbandonedGapsBeforeNackDue(t *testing.T) {
	t.Parallel()
	now := time.Unix(300, 0)
	tr := &Transport{
		reassembler: NewReassembler(50 * time.Millisecond),
		nacks:       NewNackTracker(20*time.Millisecond, 40*time.Millisecond),
	}
	tr.reassembler.now = func() time.Time { return now }
	tr.nacks.now = func() time.Time { return now }

	// Anchor at seq 0, then create two gaps (missing 1 and 3) at t=0.
	pushAndTrack(tr.reassembler, tr.nacks, Frame{Seq: 0, PathID: 1, Payload: []byte("p0"), Epoch: 1}, nil)
	pushAndTrack(tr.reassembler, tr.nacks, Frame{Seq: 2, PathID: 1, Payload: []byte("p2"), Epoch: 1}, nil)
	pushAndTrack(tr.reassembler, tr.nacks, Frame{Seq: 4, PathID: 1, Payload: []byte("p4"), Epoch: 1}, nil)

	// At t=30 ms, add a fresh gap (missing 5, seq 6 arrives).
	now = now.Add(30 * time.Millisecond)
	pushAndTrack(tr.reassembler, tr.nacks, Frame{Seq: 6, PathID: 1, Payload: []byte("p6"), Epoch: 1}, nil)

	// At t=55 ms: seqs 2 and 4 are expired (55 ms >= 50 ms), so gaps 1 and 3 are
	// abandoned in one tick; gap 5 is 25 ms old (>= 20 ms nack delay) and unexpired.
	now = now.Add(25 * time.Millisecond)
	out, due := tr.tickOnce(nil, nil)

	assertPayloads(t, out, "p2", "p4")
	assertGapStats(t, tr.reassembler, 2, 2)
	assertBuffered(t, tr.reassembler, 1)
	if len(due) != 1 || due[0] != 5 {
		t.Fatalf("due NACKs = %v, want [5]", due)
	}
	if tr.nacks.Abandoned != 2 || tr.nacks.Pending() != 1 {
		t.Fatalf("nacks = (abandoned=%d, pending=%d), want (2, 1)",
			tr.nacks.Abandoned, tr.nacks.Pending())
	}
}

func assertDeliveredStats(t *testing.T, r *Reassembler, wantDelivered, wantBytes uint64) {
	t.Helper()
	if r.Stats.Delivered != wantDelivered || r.Stats.DeliveredBytes != wantBytes {
		t.Fatalf("delivered stats = (%d, %d bytes), want (%d, %d bytes)",
			r.Stats.Delivered, r.Stats.DeliveredBytes, wantDelivered, wantBytes)
	}
}

func assertGapState(t *testing.T, r *Reassembler, wantDepth uint64, wantMissing ...uint64) {
	t.Helper()
	if got := r.GapDepth(); got != wantDepth {
		t.Fatalf("GapDepth() = %d, want %d", got, wantDepth)
	}
	missing := r.MissingSince(nil)
	if len(missing) != len(wantMissing) {
		t.Fatalf("MissingSince() = %v, want %v", missing, wantMissing)
	}
	for i, w := range wantMissing {
		if missing[i] != w {
			t.Fatalf("MissingSince()[%d] = %d, want %d", i, missing[i], w)
		}
	}
}

func TestPushInOrderFastPathInvariants(t *testing.T) {
	t.Parallel()
	nowCalls := 0
	r := NewReassembler(150 * time.Millisecond)
	r.now = func() time.Time {
		nowCalls++
		return time.Unix(1000, 0)
	}

	// First frame and steady-state in-order frame skip r.buf and r.now().
	inBuf := []byte("alpha")
	got := r.Push(Frame{Seq: 10, Payload: inBuf, Epoch: 1}, nil)
	assertPayloads(t, got, "alpha")
	if &got[0][0] != &inBuf[0] {
		t.Fatal("in-order payload should alias f.Payload without copying")
	}
	assertBuffered(t, r, 0)
	assertDeliveredStats(t, r, 1, 5)
	assertGapState(t, r, 0)
	if nowCalls != 0 {
		t.Fatalf("in-order first frame called now() %d times, want 0", nowCalls)
	}

	got = r.Push(Frame{Seq: 11, Payload: []byte("bravo!"), Epoch: 1}, nil)
	assertPayloads(t, got, "bravo!")
	assertBuffered(t, r, 0)
	assertDeliveredStats(t, r, 2, 11)
	assertGapState(t, r, 0)
	if nowCalls != 0 {
		t.Fatalf("in-order steady-state frame called now() %d times, want 0", nowCalls)
	}

	// Out-of-order frame copies f.Payload so reusing the caller buffer is safe.
	oooBuf := []byte("delta")
	got = r.Push(Frame{Seq: 13, Payload: oooBuf, Epoch: 1}, nil)
	assertPayloads(t, got)
	copy(oooBuf, "XXXXX")
	assertBuffered(t, r, 1)
	assertGapState(t, r, 1, 12)
	if nowCalls != 1 {
		t.Fatalf("out-of-order frame called now() %d times, want 1", nowCalls)
	}

	// Gap-closing in-order frame delivers directly and drains buffered seq 13.
	gapBuf := []byte("charlie")
	got = r.Push(Frame{Seq: 12, Payload: gapBuf, Epoch: 1}, nil)
	assertPayloads(t, got, "charlie", "delta")
	if &got[0][0] != &gapBuf[0] {
		t.Fatal("gap-closing in-order payload should alias f.Payload")
	}
	assertBuffered(t, r, 0)
	assertDeliveredStats(t, r, 4, 23)
	assertGapState(t, r, 0)
	if nowCalls != 1 {
		t.Fatalf("gap-closing in-order frame called now() %d times, want 1", nowCalls)
	}
}

func TestPushInOrderZeroAllocs(t *testing.T) {
	r := NewReassembler(150 * time.Millisecond)
	payload := make([]byte, 1263)
	out := make([][]byte, 0, 4)

	// Warm up stream state and dedupe map.
	seq := uint64(0)
	for i := 0; i < 16; i++ {
		out = r.Push(Frame{Seq: seq, Payload: payload, Epoch: 1}, out[:0])
		seq++
	}

	allocs := testing.AllocsPerRun(1000, func() {
		out = r.Push(Frame{Seq: seq, Payload: payload, Epoch: 1}, out[:0])
		seq++
	})
	if allocs != 0 {
		t.Fatalf("in-order Push allocated %.2f allocs/op, want 0", allocs)
	}
	if len(out) != 1 || len(out[0]) != 1263 {
		t.Fatalf("last Push returned len=%d payload=%d, want len=1 payload=1263", len(out), len(out[0]))
	}
}

func pushInOrderRange(t *testing.T, r *Reassembler, start, end uint64, epoch uint32) {
	t.Helper()
	payload := []byte("p")
	out := make([][]byte, 0, 4)
	for seq := start; seq < end; seq++ {
		out = r.Push(Frame{Seq: seq, Payload: payload, Epoch: epoch}, out[:0])
		if len(out) != 1 {
			t.Fatalf("seq %d delivered %d frames, want 1", seq, len(out))
		}
	}
}

func assertSeenMembership(t *testing.T, r *Reassembler, seq uint64, want bool) {
	t.Helper()
	if _, ok := r.seen[seq]; ok != want {
		t.Fatalf("r.seen[%d] = %v, want %v", seq, ok, want)
	}
}

func TestSeenRingWrapAroundAndReset(t *testing.T) {
	t.Parallel()
	r := NewReassembler(150 * time.Millisecond)

	// Fill the 8192-entry dedupe ring completely.
	pushInOrderRange(t, r, 0, 8192, 1)
	basePtr := &r.seenRing[0]
	baseCap := cap(r.seenRing)

	// Push 500 more frames past the 8192 window to force wrap-around.
	pushInOrderRange(t, r, 8192, 8692, 1)
	if &r.seenRing[0] != basePtr || cap(r.seenRing) != baseCap {
		t.Fatalf("seenRing reallocated on wrap: cap=%d (was %d)", cap(r.seenRing), baseCap)
	}
	if len(r.seenRing) != 8192 || len(r.seen) != 8192 || r.seenHead != 500 {
		t.Fatalf("ring state = (len=%d seen=%d head=%d), want (8192, 8192, 500)",
			len(r.seenRing), len(r.seen), r.seenHead)
	}
	assertSeenMembership(t, r, 0, false)
	assertSeenMembership(t, r, 499, false)
	assertSeenMembership(t, r, 500, true)
	if got := push(r, 8691, "dup"); len(got) != 0 || r.Stats.DuplicatesDropped != 1 {
		t.Fatalf("seq 8691 duplicate check failed: len=%d dups=%d", len(got), r.Stats.DuplicatesDropped)
	}

	// ResetStream clears cursor and length without reallocating the backing array.
	r.ResetStream()
	if len(r.seenRing) != 0 || cap(r.seenRing) != baseCap || r.seenHead != 0 {
		t.Fatalf("post-reset ring = (len=%d cap=%d head=%d), want (0, %d, 0)",
			len(r.seenRing), cap(r.seenRing), r.seenHead, baseCap)
	}
	pushInOrderRange(t, r, 0, 1, 2)
	if &r.seenRing[0] != basePtr {
		t.Fatal("post-reset Push should reuse seenRing backing array")
	}
}

func BenchmarkReassemblerTick(b *testing.B) {
	depths := []int{0, 64, 256, 512, 2048}
	for _, depth := range depths {
		b.Run(fmt.Sprintf("depth=%d", depth), func(b *testing.B) {
			now := time.Unix(1000, 0)
			r := NewReassembler(150 * time.Millisecond)
			r.now = func() time.Time { return now }
			push(r, 0, "a")
			// Leave seq 1 missing and buffer `depth` out-of-order packets.
			for i := 0; i < depth; i++ {
				push(r, uint64(2+i), "x")
			}
			now = now.Add(50 * time.Millisecond) // below 150ms deadline
			out := make([][]byte, 0, 8)
			b.ReportAllocs()
			b.ResetTimer()
			for i := 0; i < b.N; i++ {
				out = r.Tick(out[:0])
			}
		})
	}
}

func TestOutOfOrderBufferPoolReuse(t *testing.T) {
	r := NewReassembler(150 * time.Millisecond)
	var out [][]byte
	var owned []*[]byte

	out = r.pushWithOwned(Frame{Seq: 0, Payload: []byte("p0"), Epoch: 1}, out[:0], &owned)
	assertPayloads(t, out, "p0")
	if len(owned) != 0 {
		t.Fatalf("in-order push recorded %d owned buffers, want 0", len(owned))
	}

	// Out-of-order frame copies into a pooled buffer; mutating caller input is safe.
	oooIn := []byte("p2-data")
	out = r.pushWithOwned(Frame{Seq: 2, Payload: oooIn, Epoch: 1}, out[:0], &owned)
	copy(oooIn, "XXXXXXX")
	if len(out) != 0 || len(owned) != 0 {
		t.Fatalf("out-of-order push delivered %d payloads / %d owned, want 0 / 0", len(out), len(owned))
	}
	if b, ok := r.buf[2]; !ok || b.bp == nil || cap(*b.bp) < oooBufDefaultCap {
		t.Fatalf("buffered seq 2 ok=%v bp=%v, want pooled buffer with cap >= 2048", ok, b.bp)
	}

	// Gap-closing in-order frame aliases input and tracks only the drained OOO buffer.
	inBuf := []byte("p1-data")
	out = r.pushWithOwned(Frame{Seq: 1, Payload: inBuf, Epoch: 1}, out[:0], &owned)
	assertPayloads(t, out, "p1-data", "p2-data")
	if len(out) != 2 || len(out[0]) == 0 {
		t.Fatalf("gap-closing drain returned len(out)=%d, want 2 non-empty payloads", len(out))
	}
	if &out[0][0] != &inBuf[0] {
		t.Fatal("in-order gap-closing payload must alias f.Payload")
	}
	if len(owned) != 1 || owned[0] == nil {
		t.Fatalf("drain recorded %d owned buffers, want 1", len(owned))
	}

	releasePayloads(owned)
	if owned[0] != nil {
		t.Fatal("releasePayloads must clear owned slice slots")
	}
}

func TestPushOutOfOrderZeroAllocs(t *testing.T) {
	r := NewReassembler(150 * time.Millisecond)
	payload := make([]byte, 1263)
	out := make([][]byte, 0, 4)
	owned := make([]*[]byte, 0, 4)

	// Anchor stream and warm up dedupe map, indexes, and oooBufPool.
	seq := uint64(0)
	out = r.pushWithOwned(Frame{Seq: seq, Payload: payload, Epoch: 1}, out[:0], &owned)
	seq++
	for i := 0; i < 16; i++ {
		owned = owned[:0]
		out = r.pushWithOwned(Frame{Seq: seq + 1, Payload: payload, Epoch: 1}, out[:0], &owned)
		out = r.pushWithOwned(Frame{Seq: seq, Payload: payload, Epoch: 1}, out[:0], &owned)
		releasePayloads(owned)
		seq += 2
	}

	allocs := testing.AllocsPerRun(1000, func() {
		owned = owned[:0]
		out = r.pushWithOwned(Frame{Seq: seq + 1, Payload: payload, Epoch: 1}, out[:0], &owned)
		out = r.pushWithOwned(Frame{Seq: seq, Payload: payload, Epoch: 1}, out[:0], &owned)
		releasePayloads(owned)
		seq += 2
	})
	if allocs != 0 {
		t.Fatalf("steady-state out-of-order pushWithOwned allocated %.2f allocs/op, want 0", allocs)
	}
	if len(out) != 2 {
		t.Fatalf("last drain returned len=%d, want 2", len(out))
	}
	if len(out[0]) != 1263 || len(out[1]) != 1263 {
		t.Fatalf("last drain returned (%d, %d), want (1263, 1263)", len(out[0]), len(out[1]))
	}
}

func TestOutOfOrderOversizedPayloadSkipsPool(t *testing.T) {
	r := NewReassembler(150 * time.Millisecond)
	var out [][]byte
	var owned []*[]byte

	r.pushWithOwned(Frame{Seq: 0, Payload: []byte("anchor"), Epoch: 1}, out[:0], &owned)

	big := bytes.Repeat([]byte{0xab}, 4097)
	out = r.pushWithOwned(Frame{Seq: 2, Payload: big, Epoch: 1}, out[:0], &owned)
	if len(out) != 0 {
		t.Fatalf("seq 2 delivered %d payloads, want 0", len(out))
	}
	if b, ok := r.buf[2]; !ok || b.bp != nil {
		t.Fatalf("oversized seq 2 ok=%v bp=%v, want buffered with nil bp", ok, b.bp)
	}

	out = r.pushWithOwned(Frame{Seq: 1, Payload: []byte("gap"), Epoch: 1}, out[:0], &owned)
	if len(out) != 2 {
		t.Fatalf("delivered %d payloads, want 2", len(out))
	}
	if !bytes.Equal(out[1], big) {
		t.Fatalf("delivered oversized payload mismatch: len(out[1])=%d, want %d", len(out[1]), len(big))
	}
	if len(owned) != 0 {
		t.Fatalf("oversized payload recorded %d owned buffers, want 0", len(owned))
	}

	// releasePayloads must also skip pooling oversized buffers and clear the slot.
	oversized := make([]byte, 4097)
	bp := &oversized
	slots := []*[]byte{bp}
	releasePayloads(slots)
	if slots[0] != nil {
		t.Fatal("releasePayloads must clear oversized slot")
	}
	if len(oversized) != 4097 {
		t.Fatalf("oversized buffer was reset to len %d, want 4097 (not pooled)", len(oversized))
	}
}

func TestOutOfOrderZeroLengthPayload(t *testing.T) {
	r := NewReassembler(150 * time.Millisecond)
	var out [][]byte
	var owned []*[]byte

	r.pushWithOwned(Frame{Seq: 0, Payload: []byte("anchor"), Epoch: 1}, out[:0], &owned)
	r.pushWithOwned(Frame{Seq: 2, Payload: []byte{}, Epoch: 1}, out[:0], &owned)
	if b, ok := r.buf[2]; !ok || b.bp != nil {
		t.Fatalf("zero-length seq 2 ok=%v bp=%v, want buffered with nil bp", ok, b.bp)
	}

	out = r.pushWithOwned(Frame{Seq: 1, Payload: []byte("gap"), Epoch: 1}, out[:0], &owned)
	if len(out) != 2 || string(out[0]) != "gap" || len(out[1]) != 0 {
		t.Fatalf("zero-length drain = %q, want [gap \"\"]", out)
	}
	if len(owned) != 0 {
		t.Fatalf("zero-length payload recorded %d owned buffers, want 0", len(owned))
	}
}

func TestResetStreamReturnsPooledBuffers(t *testing.T) {
	r := NewReassembler(150 * time.Millisecond)
	var out [][]byte
	var owned []*[]byte

	out = r.pushWithOwned(Frame{Seq: 0, Payload: []byte("anchor"), Epoch: 1}, out[:0], &owned)
	out = r.pushWithOwned(Frame{Seq: 2, Payload: []byte("ooo-a"), Epoch: 1}, out[:0], &owned)
	out = r.pushWithOwned(Frame{Seq: 3, Payload: []byte("ooo-b"), Epoch: 1}, out[:0], &owned)
	if b, ok := r.buf[2]; !ok || b.bp == nil {
		t.Fatalf("expected pooled buffer at seq 2 before reset: ok=%v bp=%v", ok, b.bp)
	}
	if b, ok := r.buf[3]; !ok || b.bp == nil {
		t.Fatalf("expected pooled buffer at seq 3 before reset: ok=%v bp=%v", ok, b.bp)
	}
	r.resetStreamWithOwned(&owned)
	if r.Buffered() != 0 || len(owned) != 2 {
		t.Fatalf("after resetStreamWithOwned: buffered=%d owned=%d, want 0, 2", r.Buffered(), len(owned))
	}
	releasePayloads(owned)
	if owned[0] != nil || owned[1] != nil {
		t.Fatal("releasePayloads must clear owned slots after resetStreamWithOwned")
	}

	// Exported ResetStream (owned == nil) also clears buffered entries safely.
	push(r, 0, "anchor2")
	push(r, 2, "ooo-c")
	if b, ok := r.buf[2]; !ok || b.bp == nil {
		t.Fatalf("expected pooled buffer before ResetStream: ok=%v bp=%v", ok, b.bp)
	}
	r.ResetStream()
	if r.Buffered() != 0 {
		t.Fatalf("Buffered() after ResetStream = %d, want 0", r.Buffered())
	}
}

func TestReanchorReturnsPooledBuffers(t *testing.T) {
	r := NewReassembler(150 * time.Millisecond)
	var out [][]byte
	var owned []*[]byte

	// Anchor high, buffer an out-of-order packet, then trigger reanchorTo via 32 low frames.
	out = r.pushWithOwned(Frame{Seq: 100000, Payload: []byte("high"), Epoch: 1}, out[:0], &owned)
	out = r.pushWithOwned(Frame{Seq: 100002, Payload: []byte("high-ooo"), Epoch: 1}, out[:0], &owned)
	bHigh, okHigh := r.buf[100002]
	if !okHigh || bHigh.bp == nil {
		t.Fatalf("expected pooled buffer before reanchorTo: ok=%v bp=%v", okHigh, bHigh.bp)
	}
	for seq := uint64(0); seq < maxMisanchoredStreak; seq++ {
		out = r.pushWithOwned(Frame{Seq: seq, Payload: []byte("low"), Epoch: 1}, out[:0], &owned)
	}
	if r.Stats.Reanchors != 1 || r.Buffered() != 0 {
		t.Fatalf("after reanchorTo: reanchors=%d buffered=%d, want 1, 0", r.Stats.Reanchors, r.Buffered())
	}
	if len(owned) != 1 || owned[0] != bHigh.bp {
		t.Fatalf("reanchorTo collected %d owned buffers, want 1 matching buffered bp", len(owned))
	}
	releasePayloads(owned)
	if owned[0] != nil {
		t.Fatal("releasePayloads must clear owned slot after reanchorTo")
	}
}

type syncCapture struct {
	mu      sync.Mutex
	packets [][]byte
}

func (c *syncCapture) HandlePacket(_ uint32, packet []byte) {
	c.mu.Lock()
	c.packets = append(c.packets, append([]byte(nil), packet...))
	c.mu.Unlock()
}

func TestClientHomeAcceptAndTickReleasePooledBuffers(t *testing.T) {
	id := sealedID(t, 7, "client-seven-key-client-seven-32")
	cap := &syncCapture{}
	h, err := NewClientHome(regWith(t, id), 20, cap)
	if err != nil {
		t.Fatalf("NewClientHome: %v", err)
	}
	now := time.Unix(500, 0)
	h.home.now = func() time.Time { return now }

	// Anchor via Accept, then reorder via AcceptAddrPort.
	udpFrom := addr(t, "203.0.113.10:4000")
	apFrom := netip.MustParseAddrPort("203.0.113.10:4001")
	h.Accept(Frame{Seq: 0, Epoch: 1, Payload: []byte("pkt0")}.PackAs(id), udpFrom)
	h.AcceptAddrPort(Frame{Seq: 2, Epoch: 1, Payload: []byte("pkt2")}.PackAs(id), apFrom)
	h.AcceptAddrPort(Frame{Seq: 1, Epoch: 1, Payload: []byte("pkt1")}.PackAs(id), apFrom)

	// Buffer seq 4 behind missing seq 3, advance past 20ms deadline, and drain via Tick.
	h.Accept(Frame{Seq: 4, Epoch: 1, Payload: []byte("pkt4")}.PackAs(id), udpFrom)
	now = now.Add(30 * time.Millisecond)
	h.Tick()

	want := []string{"pkt0", "pkt1", "pkt2", "pkt4"}
	if len(cap.packets) != len(want) {
		t.Fatalf("delivered %d packets, want %d", len(cap.packets), len(want))
	}
	for i, w := range want {
		if string(cap.packets[i]) != w {
			t.Fatalf("packet[%d] = %q, want %q", i, cap.packets[i], w)
		}
	}
}

func TestClientStatePushOwnedBuffers(t *testing.T) {
	now := time.Unix(600, 0)
	cs := newClientState(150*time.Millisecond, func() time.Time { return now })
	var out [][]byte
	var owned []*[]byte

	out = cs.push(Frame{Seq: 0, PathID: 1, Payload: []byte("p0"), Epoch: 1}, out[:0], &owned)
	assertPayloads(t, out, "p0")
	if len(owned) != 0 {
		t.Fatalf("in-order cs.push recorded %d owned buffers, want 0", len(owned))
	}

	out = cs.push(Frame{Seq: 2, PathID: 1, Payload: []byte("p2"), Epoch: 1}, out[:0], &owned)
	if len(out) != 0 || len(owned) != 0 {
		t.Fatalf("out-of-order cs.push delivered %d payloads / %d owned, want 0 / 0", len(out), len(owned))
	}

	out = cs.push(Frame{Seq: 1, PathID: 1, Payload: []byte("p1"), Epoch: 1}, out[:0], &owned)
	assertPayloads(t, out, "p1", "p2")
	if len(owned) != 1 || owned[0] == nil {
		t.Fatalf("gap-closing cs.push recorded %d owned buffers, want 1", len(owned))
	}
	releasePayloads(owned)
	if owned[0] != nil {
		t.Fatal("releasePayloads must clear owned slot after cs.push drain")
	}
}

func BenchmarkPushOutOfOrder(b *testing.B) {
	r := NewReassembler(150 * time.Millisecond)
	payload := make([]byte, 1263)
	out := make([][]byte, 0, 4)
	owned := make([]*[]byte, 0, 4)
	out = r.pushWithOwned(Frame{Seq: 0, Payload: payload, Epoch: 1}, out[:0], &owned)
	seq := uint64(1)
	b.ReportAllocs()
	b.ResetTimer()
	for i := 0; i < b.N; i++ {
		owned = owned[:0]
		out = r.pushWithOwned(Frame{Seq: seq + 1, Payload: payload, Epoch: 1}, out[:0], &owned)
		out = r.pushWithOwned(Frame{Seq: seq, Payload: payload, Epoch: 1}, out[:0], &owned)
		releasePayloads(owned)
		seq += 2
	}
}

func BenchmarkPushInOrder(b *testing.B) {
	r := NewReassembler(150 * time.Millisecond)
	payload := make([]byte, 1263)
	out := make([][]byte, 0, 4)
	b.ResetTimer()
	for i := 0; i < b.N; i++ {
		out = r.Push(Frame{Seq: uint64(i), Payload: payload, Epoch: 1}, out[:0])
	}
}

func BenchmarkMissingScanWithDeepGap(b *testing.B) {
	r := NewReassembler(150 * time.Millisecond)
	push(r, 0, "a")
	for i := uint64(1); i <= 200; i++ {
		push(r, 2000+i, "x")
	}
	r.MissingSince(nil)
	out := make([]uint64, 0, 8)
	b.ResetTimer()
	for i := 0; i < b.N; i++ {
		out = r.MissingSince(out[:0])
	}
}
