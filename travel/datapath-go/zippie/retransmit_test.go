package zippie

import (
	"fmt"
	"testing"
	"time"
)

// Mirrors tests/test_retransmit.py::test_refuses_to_answer_the_same_seq_forever
// in the Python datapath, which has enforced this since the original
// implementation. The Go port carried the Refused counter but not the cap that
// sets it, so this behaviour was lost in the port and nothing noticed: Refused
// was declared and never incremented anywhere in the package.
//
// Why it matters beyond parity: a 17-byte NACK draws up to a 1400-byte reply.
// Uncapped, the same sequence can be requested forever. Measured before the
// fix: 1000 NACKs (17,000 bytes in) produced 1,400,000 bytes out, 82.4x
// amplification, with no upper bound.
func TestRefusesToAnswerTheSameSeqForever(t *testing.T) {
	b := NewRetransmitBuffer(30*time.Second, 1024)
	b.Record(7, []byte("x"), 0)

	if _, _, ok := b.OnNack(7); !ok {
		t.Fatal("first resend should be answered")
	}
	if _, _, ok := b.OnNack(7); !ok {
		t.Fatal("second resend should be answered")
	}
	if _, _, ok := b.OnNack(7); ok {
		t.Fatal("third resend was answered; the cap is not enforced")
	}
	if b.Stats.Refused != 1 {
		t.Errorf("Refused = %d, want 1 (stats %+v)", b.Stats.Refused, b.Stats)
	}
	if b.Stats.Resent != 2 {
		t.Errorf("Resent = %d, want 2 (stats %+v)", b.Stats.Resent, b.Stats)
	}
}

// The cap is per sequence, not global: a lossy link legitimately needs resends
// of many different sequences, and a shared budget would starve recovery.
func TestResendCapIsPerSequenceNotGlobal(t *testing.T) {
	b := NewRetransmitBuffer(30*time.Second, 1024)
	for seq := uint64(0); seq < 50; seq++ {
		b.Record(seq, []byte("x"), 0)
	}
	for seq := uint64(0); seq < 50; seq++ {
		if _, _, ok := b.OnNack(seq); !ok {
			t.Fatalf("seq %d refused on its FIRST resend; the cap is global, not per-seq", seq)
		}
	}
	if b.Stats.Refused != 0 {
		t.Errorf("Refused = %d on first-time resends of distinct sequences", b.Stats.Refused)
	}
}

// Amplification is bounded now. This is the number that matters for a service
// listening on an unauthenticated UDP port.
func TestNackAmplificationIsBounded(t *testing.T) {
	b := NewRetransmitBuffer(30*time.Second, 1024)
	payload := make([]byte, 1400)
	b.Record(7, payload, 1)

	const asks = 1000
	bytesOut := 0
	for i := 0; i < asks; i++ {
		if p, _, ok := b.OnNack(7); ok {
			bytesOut += len(p)
		}
	}
	if want := MaxResendsPerSeq * len(payload); bytesOut != want {
		t.Fatalf("emitted %d bytes for %d NACKs, want %d (cap x payload)",
			bytesOut, asks, want)
	}
	spent := asks * HeaderLen
	if ratio := float64(bytesOut) / float64(spent); ratio > 1.0 {
		t.Errorf("amplification %.2fx across %d NACKs; the cap should make sustained "+
			"asking cost the attacker more than it costs us", ratio, asks)
	}
}

func TestNackTrackerForgetBeforeOutOfOrderAndPartial(t *testing.T) {
	now := time.Unix(1000, 0)
	n := NewNackTracker(10*time.Millisecond, 100*time.Millisecond)
	n.now = func() time.Time { return now }

	n.NoteGap([]uint64{50, 10, 30, 20, 40})
	now = now.Add(20 * time.Millisecond)
	due := n.Due(nil)
	if len(due) != 5 {
		t.Fatalf("Due = %v, want all 5 sequences", due)
	}

	// Resolve 20 before ForgetBefore: 20 remains stale in seqHeap and must not
	// be counted as Abandoned when popped.
	n.Resolve(20, 0, true)
	n.ForgetBefore(35)
	if n.Pending() != 2 {
		t.Fatalf("Pending = %d, want 2 (40 and 50)", n.Pending())
	}
	if n.Abandoned != 2 {
		t.Fatalf("Abandoned = %d, want 2 (10 and 30 only)", n.Abandoned)
	}
	if _, ok := n.asked[10]; ok {
		t.Fatal("asked still contains expired seq 10")
	}
	if _, ok := n.asked[30]; ok {
		t.Fatal("asked still contains expired seq 30")
	}
	if _, ok := n.asked[40]; !ok {
		t.Fatal("asked lost unexpired seq 40")
	}

	// Idempotent repeat at the same cursor.
	n.ForgetBefore(35)
	if n.Abandoned != 2 {
		t.Fatalf("Abandoned = %d after idempotent ForgetBefore(35), want 2", n.Abandoned)
	}

	// Expire the remaining entries and verify the heap is emptied.
	n.ForgetBefore(100)
	if n.Pending() != 0 {
		t.Fatalf("Pending = %d after ForgetBefore(100), want 0", n.Pending())
	}
	if n.Abandoned != 4 {
		t.Fatalf("Abandoned = %d after ForgetBefore(100), want 4", n.Abandoned)
	}
	if len(n.seqHeap) != 0 {
		t.Fatalf("seqHeap has %d stale entries after emptying pending, want 0", len(n.seqHeap))
	}
}

func TestNackTrackerHeapClearedOnEmptyResetAndReanchor(t *testing.T) {
	n := NewNackTracker(60*time.Millisecond, 150*time.Millisecond)

	// Resolving every pending gap leaves stale entries in seqHeap until
	// ForgetBefore sees pending is empty.
	n.NoteGap([]uint64{30, 10, 20})
	n.Resolve(10, 0, true)
	n.Resolve(20, 0, true)
	n.Resolve(30, 0, true)
	n.ForgetBefore(0)
	if len(n.seqHeap) != 0 {
		t.Fatalf("seqHeap len = %d after resolving all gaps and ForgetBefore(0), want 0", len(n.seqHeap))
	}

	// ResetStream clears pending, asked, and seqHeap.
	n.NoteGap([]uint64{50, 10, 30})
	n.Resolve(10, 0, true)
	n.ResetStream()
	if n.Pending() != 0 || len(n.seqHeap) != 0 || n.forgottenBelow != 0 {
		t.Fatalf("ResetStream left state: pending=%d heap=%d forgottenBelow=%d",
			n.Pending(), len(n.seqHeap), n.forgottenBelow)
	}

	// Re-anchor (seq < forgottenBelow) clears seqHeap along with pending.
	n.NoteGap([]uint64{10050, 10010, 10030})
	n.ForgetBefore(10000)
	n.ForgetBefore(5)
	if n.Pending() != 0 || len(n.seqHeap) != 0 || n.forgottenBelow != 5 {
		t.Fatalf("re-anchor left state: pending=%d heap=%d forgottenBelow=%d",
			n.Pending(), len(n.seqHeap), n.forgottenBelow)
	}
}

func TestNackTrackerForgetBeforeScaling(t *testing.T) {
	measureNonExpiring := func(depth int) time.Duration {
		const iters = 50000
		const base = uint64(1_000_000)
		n := NewNackTracker(60*time.Millisecond, 150*time.Millisecond)
		if depth > 0 {
			gaps := make([]uint64, depth)
			for i := 0; i < depth; i++ {
				gaps[i] = base + uint64(i)
			}
			n.NoteGap(gaps)
		}
		var best time.Duration
		seq := uint64(1)
		for run := 0; run < 3; run++ {
			start := time.Now()
			for i := 0; i < iters; i++ {
				n.ForgetBefore(seq)
				seq++
			}
			d := time.Since(start)
			if run == 0 || d < best {
				best = d
			}
		}
		return best
	}

	d0 := measureNonExpiring(0)
	d64 := measureNonExpiring(64)
	d1024 := measureNonExpiring(1024)

	const maxRatio = 5.0
	if d64 > 0 && float64(d1024)/float64(d64) > maxRatio {
		t.Fatalf("non-expiring ForgetBefore scaled from depth 64 (%v) to depth 1024 (%v): ratio %.2fx > %.1fx",
			d64, d1024, float64(d1024)/float64(d64), maxRatio)
	}
	if d0 > 0 && float64(d1024)/float64(d0) > maxRatio {
		t.Fatalf("non-expiring ForgetBefore scaled from depth 0 (%v) to depth 1024 (%v): ratio %.2fx > %.1fx",
			d0, d1024, float64(d1024)/float64(d0), maxRatio)
	}

	// Expiring calls across depths 64, 256, 512, 1024 abandon only sequences < seq.
	for _, depth := range []int{64, 256, 512, 1024} {
		n := NewNackTracker(60*time.Millisecond, 150*time.Millisecond)
		gaps := make([]uint64, depth)
		for i := 0; i < depth; i++ {
			gaps[i] = uint64(depth - i) // descending order
		}
		n.NoteGap(gaps)
		n.ForgetBefore(11)
		if n.Abandoned != 10 || n.Pending() != depth-10 {
			t.Fatalf("depth %d: Abandoned=%d Pending=%d, want 10 and %d",
				depth, n.Abandoned, n.Pending(), depth-10)
		}
	}
}

func TestNackTrackerNextDeadline(t *testing.T) {
	now := time.Unix(1000, 0)
	n := NewNackTracker(60*time.Millisecond, 150*time.Millisecond)
	n.now = func() time.Time { return now }

	if _, ok := n.NextDeadline(); ok {
		t.Fatal("empty tracker must have no deadline")
	}

	// Two legs in play: fastLeg at 100, slowLeg at 20.
	n.Resolve(100, 0, true)
	n.Resolve(20, 1, true)

	// Gap at 30 noted at t=0 -> delay deadline is t+60ms.
	t0 := now
	n.NoteGap([]uint64{30})
	dl, ok := n.NextDeadline()
	if !ok || !dl.Equal(t0.Add(60*time.Millisecond)) {
		t.Fatalf("delay NextDeadline = (%v, %v), want (%v, true)", dl, ok, t0.Add(60*time.Millisecond))
	}

	// At t+60ms, Due moves seq 30 into gatedHeap/maxDelayQueue (held by slowLeg at 20).
	// legWatch records slowLeg at t+60ms, so maxDelay (t0+150ms) is earlier than legWatch stall (t0+210ms).
	now = t0.Add(60 * time.Millisecond)
	if due := n.Due(nil); len(due) != 0 {
		t.Fatalf("Due = %v while gate-held, want empty", due)
	}
	dl, ok = n.NextDeadline()
	if !ok || !dl.Equal(t0.Add(150*time.Millisecond)) {
		t.Fatalf("gate-held NextDeadline = (%v, %v), want (%v, true)", dl, ok, t0.Add(150*time.Millisecond))
	}

	// When slowLeg advances via Resolve to a sequence still <= minSeq before Due
	// refreshes legWatch, legWatch is stale (mark.seq != seq), yet both
	// nextGatedDeadline and NextDeadline must still return valid deadlines.
	now = t0.Add(70 * time.Millisecond)
	n.Resolve(25, 1, true)
	wantStall := now.Add(150*time.Millisecond + time.Nanosecond)
	if gdl, gok := n.nextGatedDeadline(30); !gok || !gdl.Equal(wantStall) {
		t.Fatalf("stale legWatch nextGatedDeadline = (%v, %v), want (%v, true)", gdl, gok, wantStall)
	}
	dl, ok = n.NextDeadline()
	if !ok || !dl.Equal(t0.Add(150*time.Millisecond)) {
		t.Fatalf("stale legWatch NextDeadline = (%v, %v), want (%v, true)", dl, ok, t0.Add(150*time.Millisecond))
	}

	// When slowLeg advances past 30, NextDeadline becomes immediate (now).
	now = t0.Add(80 * time.Millisecond)
	n.Resolve(35, 1, true)
	dl, ok = n.NextDeadline()
	if !ok || !dl.Equal(now) {
		t.Fatalf("unblocked NextDeadline = (%v, %v), want (%v, true)", dl, ok, now)
	}

	// Once Due emits seq 30, all pending gaps are asked -> no further deadline.
	if due := n.Due(nil); len(due) != 1 || due[0] != 30 {
		t.Fatalf("Due = %v, want [30]", due)
	}
	if _, ok := n.NextDeadline(); ok {
		t.Fatal("tracker with only already-asked gaps must have no deadline")
	}
}

func BenchmarkNackTrackerDue(b *testing.B) {
	depths := []int{0, 64, 256, 512, 2048}

	for _, depth := range depths {
		b.Run(fmt.Sprintf("delay_wait/depth=%d", depth), func(b *testing.B) {
			now := time.Unix(1000, 0)
			n := NewNackTracker(60*time.Millisecond, 150*time.Millisecond)
			n.now = func() time.Time { return now }
			if depth > 0 {
				gaps := make([]uint64, depth)
				for i := 0; i < depth; i++ {
					gaps[i] = uint64(100 + i)
				}
				n.NoteGap(gaps)
			}
			now = now.Add(20 * time.Millisecond) // below 60ms delay
			out := make([]uint64, 0, 8)
			b.ReportAllocs()
			b.ResetTimer()
			for i := 0; i < b.N; i++ {
				out = n.Due(out[:0])
			}
		})
	}

	for _, depth := range depths {
		b.Run(fmt.Sprintf("gate_held/depth=%d", depth), func(b *testing.B) {
			now := time.Unix(1000, 0)
			n := NewNackTracker(60*time.Millisecond, 150*time.Millisecond)
			n.now = func() time.Time { return now }
			n.Resolve(10000, 0, true)
			n.Resolve(50, 1, true)
			if depth > 0 {
				gaps := make([]uint64, depth)
				for i := 0; i < depth; i++ {
					gaps[i] = uint64(100 + i)
				}
				n.NoteGap(gaps)
			}
			// Past 60ms delay, below 150ms maxDelay; first Due moves gaps to gatedHeap.
			now = now.Add(80 * time.Millisecond)
			out := n.Due(make([]uint64, 0, 8))
			if len(out) != 0 {
				b.Fatalf("expected 0 due while gate-held, got %d", len(out))
			}
			b.ReportAllocs()
			b.ResetTimer()
			for i := 0; i < b.N; i++ {
				out = n.Due(out[:0])
			}
		})
	}
}

func BenchmarkForgetBefore(b *testing.B) {
	depths := []int{0, 64, 256, 512, 1024}

	for _, depth := range depths {
		b.Run(fmt.Sprintf("non_expiring/depth=%d", depth), func(b *testing.B) {
			const base = uint64(1 << 40)
			n := NewNackTracker(60*time.Millisecond, 150*time.Millisecond)
			if depth > 0 {
				gaps := make([]uint64, depth)
				for i := 0; i < depth; i++ {
					gaps[i] = base + uint64(i)
				}
				n.NoteGap(gaps)
			}
			b.ReportAllocs()
			b.ResetTimer()
			for i := 0; i < b.N; i++ {
				n.ForgetBefore(uint64(i + 1))
			}
		})
	}

	for _, depth := range depths {
		b.Run(fmt.Sprintf("expiring/depth=%d", depth), func(b *testing.B) {
			const batch = 64
			const base = uint64(1 << 40)
			n := NewNackTracker(60*time.Millisecond, 150*time.Millisecond)
			if depth > 0 {
				gaps := make([]uint64, depth)
				for i := 0; i < depth; i++ {
					gaps[i] = base + uint64(i)
				}
				n.NoteGap(gaps)
			}
			expiring := make([]uint64, batch)
			seq := uint64(1)
			refill := func(start uint64) {
				for j := 0; j < batch; j++ {
					expiring[j] = start + uint64(j)
				}
				n.NoteGap(expiring)
			}
			refill(seq)
			b.ReportAllocs()
			b.ResetTimer()
			for i := 0; i < b.N; i++ {
				if i > 0 && i%batch == 0 {
					b.StopTimer()
					refill(seq)
					b.StartTimer()
				}
				n.ForgetBefore(seq + 1)
				seq++
			}
		})
	}
}
