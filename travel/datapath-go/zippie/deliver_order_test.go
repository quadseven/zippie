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

	const packets, perBurst = 20000, 20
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

	var send sync.WaitGroup
	for i := range legs {
		send.Add(1)
		go func(i int) {
			defer send.Done()
			to := tr.links[uint8(i)].conn.LocalAddr().(*net.UDPAddr)
			for seq := i; seq < packets; seq += len(legs) {
				payload := make([]byte, 8)
				binary.BigEndian.PutUint64(payload, uint64(seq))
				frame := Frame{Seq: uint64(seq), PathID: uint8(i), Epoch: 7, Payload: payload}
				if _, err := legs[i].WriteToUDP(frame.Pack(), to); err != nil {
					t.Error(err)
					return
				}
				if seq%perBurst == i {
					time.Sleep(50 * time.Microsecond)
				}
			}
		}(i)
	}
	defer send.Wait()

	buf := make([]byte, 64)
	got, last := 0, uint64(0)
	for {
		if err := wg.SetReadDeadline(time.Now().Add(500 * time.Millisecond)); err != nil {
			t.Fatal(err)
		}
		n, err := wg.Read(buf)
		if err != nil {
			break
		}
		seq := binary.BigEndian.Uint64(buf[:n])
		if got > 0 && seq < last {
			t.Fatalf("packet %d left after packet %d", seq, last)
		}
		got, last = got+1, seq
	}
	if got < packets/2 {
		t.Fatalf("only %d of %d packets arrived, too few to judge", got, packets)
	}
}
