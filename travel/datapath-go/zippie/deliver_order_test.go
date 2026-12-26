package zippie

import (
	"encoding/binary"
	"net"
	"sync"
	"testing"
	"time"
)

// Each leg has its own reader goroutine. The reassembler puts the packets in
// order, and that order has to survive the way out: TCP inside the tunnel reads
// a late packet as a lost one and slows down (#733).
func TestPacketsFromTwoLegsLeaveInOrder(t *testing.T) {
	tr := newTestTransport(t)
	wg, err := net.ListenUDP("udp4", &net.UDPAddr{IP: net.IPv4(127, 0, 0, 1)})
	if err != nil {
		t.Fatal(err)
	}
	defer wg.Close()
	tr.wgPeer.Store(wg.LocalAddr().(*net.UDPAddr))

	const rounds, perLeg = 1000, 16
	legs := make([]*net.UDPConn, 2)
	for i := range legs {
		far, err := net.ListenUDP("udp4", &net.UDPAddr{IP: net.IPv4(127, 0, 0, 1)})
		if err != nil {
			t.Fatal(err)
		}
		defer far.Close()
		legs[i] = far
		id := uint8(i)
		if err := tr.AddLink(LinkEndpoint{PathID: id, Name: "wan", Remote: far.LocalAddr().(*net.UDPAddr), Weight: 1}); err != nil {
			t.Fatal(err)
		}
		l := tr.links[id]
		tr.wg.Add(1)
		go tr.readLink(l)
	}
	// Runs before the transport's own cleanup, so the readers end first.
	defer func() {
		for _, l := range tr.links {
			l.conn.Close()
		}
		tr.wg.Wait()
	}()

	send := func(leg int, seq uint64) {
		payload := make([]byte, 8)
		binary.BigEndian.PutUint64(payload, seq)
		frame := Frame{Seq: seq, PathID: uint8(leg), Epoch: 7, Payload: payload}
		to := tr.links[uint8(leg)].conn.LocalAddr().(*net.UDPAddr)
		if _, err := legs[leg].WriteToUDP(frame.Pack(), to); err != nil {
			t.Error(err)
		}
	}
	buf := make([]byte, 64)
	next := uint64(0)
	receive := func() {
		t.Helper()
		if err := wg.SetReadDeadline(time.Now().Add(10 * time.Second)); err != nil {
			t.Fatal(err)
		}
		n, err := wg.Read(buf)
		if err != nil {
			t.Fatalf("packet %d never left: %v", next, err)
		}
		if seq := binary.BigEndian.Uint64(buf[:n]); seq != next {
			t.Fatalf("packet %d left where packet %d was due", seq, next)
		}
		next++
	}

	// Alone, because the first frame to arrive says where the stream starts.
	send(0, 0)
	receive()
	// Both legs send at once, and the next round waits for this one, so no
	// socket overflows and a slow machine only takes longer.
	for round := 0; round < rounds; round++ {
		first := next
		var sending sync.WaitGroup
		for leg := range legs {
			sending.Add(1)
			go func(leg int) {
				defer sending.Done()
				for i := 0; i < perLeg; i++ {
					send(leg, first+uint64(i*len(legs)+leg))
				}
			}(leg)
		}
		sending.Wait()
		for i := 0; i < perLeg*len(legs); i++ {
			receive()
		}
	}
}
