package zippie

import (
	"fmt"
	"testing"
	"time"
)

func push(r *Reassembler, seq uint64, payload string) [][]byte {
	return r.Push(Frame{Seq: seq, Payload: []byte(payload), Epoch: 1}, nil)
}

func TestDeliversInOrder(t *testing.T) {
	r := NewReassembler(150 * time.Millisecond)
	if got := push(r, 0, "a"); len(got) != 1 || string(got[0]) != "a" {
		t.Fatalf("first packet should deliver immediately, got %q", got)
	}
	if got := push(r, 1, "b"); len(got) != 1 || string(got[0]) != "b" {
		t.Fatalf("in-order packet should deliver, got %q", got)
	}
}

func TestOutOfOrderIsHeldThenReleasedTogether(t *testing.T) {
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
	// Counts alone cannot distinguish a handshake exchange from real traffic;
	// the route gate keys on volume (#2161).
	r := NewReassembler(150 * time.Millisecond)
	push(r, 0, "12345")
	if r.Stats.DeliveredBytes != 5 {
		t.Fatalf("DeliveredBytes = %d, want 5", r.Stats.DeliveredBytes)
	}
}

func TestGapDepthIsVisible(t *testing.T) {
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
