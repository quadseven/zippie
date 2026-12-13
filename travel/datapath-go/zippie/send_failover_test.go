package zippie

import (
	"bytes"
	"net"
	"testing"
	"time"
)

func TestSendFailoverOnClosedLink(t *testing.T) {
	t.Parallel()
	tr := newTestTransport(t)
	tap1, addr1 := wiretap(t)
	tap2, addr2 := wiretap(t)

	if err := tr.AddLink(LinkEndpoint{PathID: 1, Name: "eth0", Remote: addr1, Weight: 10}); err != nil {
		t.Fatal(err)
	}
	if err := tr.AddLink(LinkEndpoint{PathID: 2, Name: "lte", Remote: addr2, Weight: 10}); err != nil {
		t.Fatal(err)
	}

	payload := bytes.Repeat([]byte{'A'}, 500)
	tr.linkMu.Lock()
	_ = tr.links[1].conn.Close()
	ids, frames, _ := tr.scheduler.BuildAs(payload, ModeSpray, tr.cfg.Epoch, tr.signIdent(), nil)
	tr.linkMu.Unlock()
	if len(ids) != 1 || ids[0] != 1 {
		t.Fatalf("expected primary target [1], got %v", ids)
	}
	seq0 := frameSeq(frames[0])
	tr.sendBuiltFrames(payload, ids, frames)
	tr.retxMu.Lock()
	retained, avoid, ok := tr.retransmit.OnNack(seq0)
	tr.retxMu.Unlock()

	if !ok || avoid != 2 || !bytes.Equal(retained, payload) {
		t.Fatalf("retransmit.OnNack(%d) = ok:%v avoid:%d len:%d; want ok:true avoid:2 len:%d",
			seq0, ok, avoid, len(retained), len(payload))
	}
	if got := tr.Stats.SendErrors.Load(); got != 1 {
		t.Fatalf("SendErrors = %d, want 1", got)
	}
	if got := tr.Stats.Sent.Load(); got != 1 {
		t.Fatalf("Sent = %d, want 1", got)
	}

	raw := readWith(t, tap2, time.Second)
	f, err := Unpack(raw)
	if err != nil {
		t.Fatalf("Unpack: %v", err)
	}
	if f.Seq != seq0 || f.PathID != 2 || f.Flags != 0 || f.Epoch != tr.cfg.Epoch || !bytes.Equal(f.Payload, payload) {
		t.Fatalf("failover frame = {seq:%d path:%d flags:%d epoch:%d len:%d}; want seq:%d path:2 flags:0 epoch:%d len:%d",
			f.Seq, f.PathID, f.Flags, f.Epoch, len(f.Payload), seq0, tr.cfg.Epoch, len(payload))
	}
	if got := drainWire(t, tap1, 50*time.Millisecond); len(got) != 0 {
		t.Fatalf("closed link 1 unexpectedly delivered %d frames", len(got))
	}
}

func TestSendFailoverOnRateLimitedLinkUpdatesFECPaths(t *testing.T) {
	t.Parallel()
	tr := newTestTransport(t)
	tap1, addr1 := wiretap(t)
	tap2, addr2 := wiretap(t)

	if err := tr.AddLink(LinkEndpoint{PathID: 1, Name: "capped", Remote: addr1, Weight: 1000, MaxKbps: 8}); err != nil {
		t.Fatal(err)
	}
	if err := tr.AddLink(LinkEndpoint{PathID: 2, Name: "uncapped", Remote: addr2, Weight: 1, MaxKbps: 0}); err != nil {
		t.Fatal(err)
	}

	payload0 := bytes.Repeat([]byte{'B'}, 500)
	payload1 := bytes.Repeat([]byte{'C'}, 500)

	tr.fecEnc = NewFECEncoder(2)
	// Drain link 1's 1000-byte token bucket so the next 500-byte frame is refused.
	tr.linkMu.Lock()
	drained := tr.links[1].limiter.Load().Allow(1000)
	if !drained {
		tr.linkMu.Unlock()
		t.Fatal("failed to drain link 1 limiter")
	}

	ids0, frames0, _ := tr.scheduler.BuildAs(payload0, ModeSpray, tr.cfg.Epoch, tr.signIdent(), nil)
	tr.linkMu.Unlock()
	if len(ids0) != 1 || ids0[0] != 1 {
		t.Fatalf("expected primary target [1], got %v", ids0)
	}
	seq0 := frameSeq(frames0[0])
	tr.sendBuiltFrames(payload0, ids0, frames0)

	// Verify FEC encoder recorded the actual failover path (2), not the refused path (1).
	if !bytes.Equal(tr.fecEnc.paths, []uint8{2}) {
		t.Fatalf("fecEnc.paths = %v, want [2] (failover path)", tr.fecEnc.paths)
	}

	// Send second frame to complete the K=2 FEC group; link 2 carries both data frames.
	tr.linkMu.Lock()
	ids1, frames1, _ := tr.scheduler.BuildAs(payload1, ModeSpray, tr.cfg.Epoch, tr.signIdent(), nil)
	tr.linkMu.Unlock()
	tr.sendBuiltFrames(payload1, ids1, frames1)

	// Both data frames (517 bytes each) were scheduled to capped link 1 (weight
	// 1000 vs 1) after its 1000-byte bucket was drained, so both were refused
	// and failed over to link 2. The K=2 FEC parity frame then chose link 1
	// (0 group frames carried vs 2 on link 2) and was also refused: 2 + 1 = 3.
	if got := tr.Stats.RateLimited.Load(); got != 3 {
		t.Fatalf("RateLimited = %d, want 3", got)
	}

	wire2 := drainWire(t, tap2, 150*time.Millisecond)
	data2, _ := splitParity(t, wire2)
	if len(data2) != 2 {
		t.Fatalf("link 2 received %d data frames, want 2", len(data2))
	}
	f0, err := Unpack(data2[0])
	if err != nil {
		t.Fatalf("Unpack: %v", err)
	}
	if f0.Seq != seq0 || f0.PathID != 2 || !bytes.Equal(f0.Payload, payload0) {
		t.Fatalf("frame 0 = {seq:%d path:%d}; want seq:%d path:2", f0.Seq, f0.PathID, seq0)
	}
	_ = tap1
}

func TestAllLinksFailedRecordsRetransmitAndAnswerNackFailsOver(t *testing.T) {
	t.Parallel()
	tr := newTestTransport(t)
	_, addr1 := wiretap(t)
	_, addr2 := wiretap(t)
	tap3, addr3 := wiretap(t)

	if err := tr.AddLink(LinkEndpoint{PathID: 1, Name: "leg1", Remote: addr1, Weight: 10}); err != nil {
		t.Fatal(err)
	}
	if err := tr.AddLink(LinkEndpoint{PathID: 2, Name: "leg2", Remote: addr2, Weight: 10}); err != nil {
		t.Fatal(err)
	}

	payload := bytes.Repeat([]byte{'D'}, 500)
	tr.linkMu.Lock()
	_ = tr.links[1].conn.Close()
	_ = tr.links[2].conn.Close()
	ids, frames, _ := tr.scheduler.BuildAs(payload, ModeSpray, tr.cfg.Epoch, tr.signIdent(), nil)
	tr.linkMu.Unlock()
	seq0 := frameSeq(frames[0])
	tr.sendBuiltFrames(payload, ids, frames)

	// Confirm seq0 is recorded in RetransmitBuffer even though all links failed.
	tr.retxMu.Lock()
	retained, avoid, ok := tr.retransmit.OnNack(seq0)
	unanswerable := tr.retransmit.Stats.Unanswerable
	tr.retxMu.Unlock()

	if !ok || !bytes.Equal(retained, payload) || avoid != ids[0] {
		t.Fatalf("OnNack(%d) = ok:%v avoid:%d; want ok:true avoid:%d", seq0, ok, avoid, ids[0])
	}
	if unanswerable != 0 {
		t.Fatalf("Unanswerable = %d, want 0", unanswerable)
	}

	// Now test answerNack multi-candidate failover:
	// Add a rate-limited leg (PathID 4) ahead of a healthy uncapped leg (PathID 3).
	_, addr4 := wiretap(t)
	if err := tr.AddLink(LinkEndpoint{PathID: 4, Name: "capped", Remote: addr4, Weight: 10, MaxKbps: 8}); err != nil {
		t.Fatal(err)
	}
	if err := tr.AddLink(LinkEndpoint{PathID: 3, Name: "healthy", Remote: addr3, Weight: 10}); err != nil {
		t.Fatal(err)
	}

	tr.linkMu.RLock()
	lim4 := tr.links[4].limiter.Load()
	tr.linkMu.RUnlock()
	if !lim4.Allow(1000) {
		t.Fatal("failed to drain leg 4 limiter")
	}
	tr.retxMu.Lock()
	tr.retransmit.Record(seq0, payload, 1)
	tr.retxMu.Unlock()
	tr.answerNack(seq0)

	raw := readWith(t, tap3, time.Second)
	f, err := Unpack(raw)
	if err != nil {
		t.Fatalf("Unpack: %v", err)
	}
	if f.Seq != seq0 || f.PathID != 3 || !f.IsRetransmit() || !bytes.Equal(f.Payload, payload) {
		t.Fatalf("nack reply = {seq:%d path:%d flags:%d}; want seq:%d path:3 FlagRetransmit",
			f.Seq, f.PathID, f.Flags, seq0)
	}
}

func TestLoopbackMidStreamLinkFailureHasZeroAbandonedGaps(t *testing.T) {
	t.Parallel()
	wgSink, err := net.ListenUDP("udp4", &net.UDPAddr{IP: net.IPv4(127, 0, 0, 1), Port: 0})
	if err != nil {
		t.Fatal(err)
	}
	defer wgSink.Close()

	// Allocate two receiver listening addresses by binding and releasing probes.
	probe1, err := net.ListenUDP("udp4", &net.UDPAddr{IP: net.IPv4(127, 0, 0, 1), Port: 0})
	if err != nil {
		t.Fatal(err)
	}
	rxAddr1 := probe1.LocalAddr().(*net.UDPAddr)
	probe1.Close()

	probe2, err := net.ListenUDP("udp4", &net.UDPAddr{IP: net.IPv4(127, 0, 0, 1), Port: 0})
	if err != nil {
		t.Fatal(err)
	}
	rxAddr2 := probe2.LocalAddr().(*net.UDPAddr)
	probe2.Close()

	reorderDeadline := 300 * time.Millisecond
	rx, err := New(Config{
		LocalBind:       &net.UDPAddr{IP: net.IPv4(127, 0, 0, 1), Port: 0},
		ReorderDeadline: reorderDeadline,
		Roam:            true,
		WGPeer:          wgSink.LocalAddr().(*net.UDPAddr),
		Classifier:      ClassifierConfig{DuplicateEnabled: false},
		Epoch:           100,
	})
	if err != nil {
		t.Fatal(err)
	}
	defer rx.Close()
	if err := rx.AddLink(LinkEndpoint{PathID: 1, Name: "rx1", Remote: rxAddr1, Listen: rxAddr1, Weight: 10}); err != nil {
		t.Fatal(err)
	}
	if err := rx.AddLink(LinkEndpoint{PathID: 2, Name: "rx2", Remote: rxAddr2, Listen: rxAddr2, Weight: 10}); err != nil {
		t.Fatal(err)
	}
	go rx.Run()

	tx, err := New(Config{
		LocalBind:       &net.UDPAddr{IP: net.IPv4(127, 0, 0, 1), Port: 0},
		ReorderDeadline: reorderDeadline,
		Classifier:      ClassifierConfig{DuplicateEnabled: false},
		Epoch:           200,
	})
	if err != nil {
		t.Fatal(err)
	}
	defer tx.Close()
	if err := tx.AddLink(LinkEndpoint{PathID: 1, Name: "tx1", Remote: rxAddr1, Weight: 10}); err != nil {
		t.Fatal(err)
	}
	if err := tx.AddLink(LinkEndpoint{PathID: 2, Name: "tx2", Remote: rxAddr2, Weight: 10}); err != nil {
		t.Fatal(err)
	}
	go tx.Run()

	wgSrc, err := net.DialUDP("udp4", nil, tx.local.LocalAddr().(*net.UDPAddr))
	if err != nil {
		t.Fatal(err)
	}
	defer wgSrc.Close()

	const total = 12
	payloads := make([][]byte, total)
	for i := range payloads {
		payloads[i] = bytes.Repeat([]byte{byte(0x20 + i)}, 500)
	}

	received := make([][]byte, 0, total)
	buf := make([]byte, 65535)
	start := time.Now()
	for i, p := range payloads {
		if i == 4 {
			// Inject a mid-stream socket failure on link 1.
			tx.linkMu.RLock()
			_ = tx.links[1].conn.Close()
			tx.linkMu.RUnlock()
		}
		if _, err := wgSrc.Write(p); err != nil {
			t.Fatalf("write %d: %v", i, err)
		}
		if i == 0 {
			// Wait for seq 0 to anchor the receiver before spraying seq 1 on the other leg.
			_ = wgSink.SetReadDeadline(time.Now().Add(reorderDeadline))
			n, _, err := wgSink.ReadFromUDP(buf)
			if err != nil {
				t.Fatalf("received 0/%d payloads before timeout: %v", total, err)
			}
			received = append(received, append([]byte(nil), buf[:n]...))
			continue
		}
		time.Sleep(2 * time.Millisecond)
	}

	for len(received) < total {
		_ = wgSink.SetReadDeadline(time.Now().Add(reorderDeadline))
		n, _, err := wgSink.ReadFromUDP(buf)
		if err != nil {
			t.Fatalf("received %d/%d payloads before timeout: %v", len(received), total, err)
		}
		received = append(received, append([]byte(nil), buf[:n]...))
	}
	elapsed := time.Since(start)

	for i := range payloads {
		if !bytes.Equal(received[i], payloads[i]) {
			t.Fatalf("payload %d mismatch", i)
		}
	}
	rx.rxMu.Lock()
	abandoned := rx.reassembler.Stats.GapsAbandoned
	rx.rxMu.Unlock()
	if abandoned != 0 {
		t.Fatalf("GapsAbandoned = %d, want 0", abandoned)
	}
	if elapsed >= reorderDeadline {
		t.Fatalf("delivery took %v, expected well below ReorderDeadline (%v)", elapsed, reorderDeadline)
	}
}
