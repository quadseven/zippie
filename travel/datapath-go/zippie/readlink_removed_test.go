package zippie

import (
	"net"
	"testing"
	"time"
)

// A frame already read off a link's socket when RemoveLink runs must not
// resurrect the link's bookkeeping (#389). readLink is driven directly with a
// link the transport does not know, which is exactly the state RemoveLink
// leaves behind for a reader that is mid-frame.
func TestReadLinkIgnoresFramesFromRemovedLink(t *testing.T) {
	t.Parallel()
	tr := newTestTransport(t)
	conn, err := net.ListenUDP("udp4", &net.UDPAddr{IP: net.IPv4(127, 0, 0, 1), Port: 0})
	if err != nil {
		t.Fatal(err)
	}
	defer conn.Close()
	l := &link{ep: LinkEndpoint{PathID: 9, Name: "gone"}, conn: conn}

	tr.wg.Add(1)
	done := make(chan struct{})
	go func() { tr.readLink(l); close(done) }()

	probe := Frame{Seq: 1, PathID: 9, Epoch: 7, Flags: FlagKeepalive}.Pack()
	tx, err := net.DialUDP("udp4", nil, conn.LocalAddr().(*net.UDPAddr))
	if err != nil {
		t.Fatal(err)
	}
	defer tx.Close()
	if _, err := tx.Write(probe); err != nil {
		t.Fatal(err)
	}
	deadline := time.Now().Add(2 * time.Second)
	for tr.Stats.Received.Load() == 0 && time.Now().Before(deadline) {
		time.Sleep(5 * time.Millisecond)
	}
	if tr.Stats.Received.Load() == 0 {
		t.Fatal("frame was never read")
	}
	conn.Close()
	<-done

	tr.linkMu.RLock()
	defer tr.linkMu.RUnlock()
	if _, ok := tr.linkRX[9]; ok {
		t.Fatal("frame from an unregistered link recreated linkRX")
	}
}

func TestReadLinkDeliversDrainedBurstWhenLegRemovedMidFrame(t *testing.T) {
	wg, err := net.ListenUDP("udp4", &net.UDPAddr{IP: net.IPv4(127, 0, 0, 1)})
	if err != nil {
		t.Fatal(err)
	}
	defer wg.Close()

	tr, err := New(Config{
		LocalBind: &net.UDPAddr{IP: net.IPv4(127, 0, 0, 1)},
		WGPeer:    wg.LocalAddr().(*net.UDPAddr),
		Epoch:     7,
	})
	if err != nil {
		t.Fatal(err)
	}
	defer tr.Close()

	far1, err := net.ListenUDP("udp4", &net.UDPAddr{IP: net.IPv4(127, 0, 0, 1)})
	if err != nil {
		t.Fatal(err)
	}
	defer far1.Close()
	far2, err := net.ListenUDP("udp4", &net.UDPAddr{IP: net.IPv4(127, 0, 0, 1)})
	if err != nil {
		t.Fatal(err)
	}
	defer far2.Close()

	if err := tr.AddLink(LinkEndpoint{PathID: 1, Name: "leg1", Remote: far1.LocalAddr().(*net.UDPAddr), Weight: 100}); err != nil {
		t.Fatal(err)
	}
	if err := tr.AddLink(LinkEndpoint{PathID: 2, Name: "leg2", Remote: far2.LocalAddr().(*net.UDPAddr), Weight: 100}); err != nil {
		t.Fatal(err)
	}

	tr.linkMu.RLock()
	leg1Addr := tr.links[1].conn.LocalAddr().(*net.UDPAddr)
	leg2Addr := tr.links[2].conn.LocalAddr().(*net.UDPAddr)
	tr.linkMu.RUnlock()

	sendTo := func(from *net.UDPConn, dst *net.UDPAddr, seq uint64, pathID uint8, body string) {
		wire := Frame{Seq: seq, PathID: pathID, Epoch: 7, Payload: []byte(body)}.Pack()
		if _, werr := from.WriteToUDP(wire, dst); werr != nil {
			t.Fatalf("WriteToUDP seq %d: %v", seq, werr)
		}
	}
	recvWG := func() (string, bool) {
		var buf [256]byte
		_ = wg.SetReadDeadline(time.Now().Add(80 * time.Millisecond))
		n, _, rerr := wg.ReadFromUDP(buf[:])
		if rerr != nil {
			return "", false
		}
		return string(buf[:n]), true
	}

	// Deliver seq 0, then buffer seq 2, 3, 4 on leg 2 behind missing seq 1.
	sendTo(far2, leg2Addr, 0, 2, "pkt-0")
	if got, ok := recvWG(); !ok || got != "pkt-0" {
		t.Fatalf("initial delivery = %q (ok=%v), want pkt-0", got, ok)
	}
	sendTo(far2, leg2Addr, 2, 2, "pkt-2")
	sendTo(far2, leg2Addr, 3, 2, "pkt-3")
	sendTo(far2, leg2Addr, 4, 2, "pkt-4")

	deadline := time.Now().Add(time.Second)
	for time.Now().Before(deadline) {
		tr.rxMu.Lock()
		b := tr.reassembler.Buffered()
		tr.rxMu.Unlock()
		if b == 3 {
			break
		}
		time.Sleep(2 * time.Millisecond)
	}

	// Hold deliverMu so leg 1's reader passes the active check and parks at
	// deliverMu, then remove leg 1 (as SyncLinks rebind/removal does).
	tr.deliverMu.Lock()
	sendTo(far1, leg1Addr, 1, 1, "pkt-1")
	for tr.Stats.Received.Load() < 5 && time.Now().Before(deadline) {
		time.Sleep(2 * time.Millisecond)
	}
	if tr.Stats.Received.Load() < 5 {
		tr.deliverMu.Unlock()
		t.Fatal("leg 1 never unpacked seq 1")
	}
	tr.RemoveLink(1)
	tr.deliverMu.Unlock()

	var delivered []string
	for i := 0; i < 4; i++ {
		if got, ok := recvWG(); ok {
			delivered = append(delivered, got)
		}
	}
	tr.rxMu.Lock()
	statDelivered := tr.reassembler.Stats.Delivered
	remainingBuf := tr.reassembler.Buffered()
	tr.rxMu.Unlock()

	if len(delivered) != 4 {
		t.Fatalf("WireGuard received %v (%d packets) while reassembler reports Delivered=%d Buffered=%d",
			delivered, len(delivered), statDelivered, remainingBuf)
	}
	tr.linkMu.RLock()
	_, resurrected := tr.linkRX[1]
	tr.linkMu.RUnlock()
	if resurrected {
		t.Fatal("removed leg 1 recreated linkRX")
	}
}
