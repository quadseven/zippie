//go:build linux

package zippie

import (
	"net"
	"syscall"
	"testing"
	"time"
)

// listenTOS is a leg's far end that sees the TOS byte.
func listenTOS(t *testing.T) *net.UDPConn {
	t.Helper()
	conn, err := net.ListenUDP("udp4", freeUDPAddr(t))
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { conn.Close() })
	if err := receiveTOS(conn); err != nil {
		t.Fatal(err)
	}
	return conn
}

// nextData skips keepalives and returns the next data frame and its TOS byte.
func nextData(t *testing.T, conn *net.UDPConn) (Frame, uint8) {
	t.Helper()
	buf, oob := make([]byte, 2048), make([]byte, 64)
	conn.SetReadDeadline(time.Now().Add(2 * time.Second))
	for {
		n, oobn, _, _, err := conn.ReadMsgUDP(buf, oob)
		if err != nil {
			t.Fatal(err)
		}
		f, err := Unpack(buf[:n])
		if err != nil {
			t.Fatal(err)
		}
		if !f.IsKeepalive() {
			return f, tosOf(oob[:oobn])
		}
	}
}

// ECT(1) is 01 (RFC 3168, section 5) and EF is DSCP 46 (RFC 3246, section 2.7).
func TestAMarkedPacketGoesFirstOnTheQuickestLeg(t *testing.T) {
	t.Parallel()
	for _, on := range []bool{true, false} {
		slow, quick := listenTOS(t), listenTOS(t)
		cfg := TravelConfig{Local: freeUDPAddr(t), ReorderDeadline: time.Second}
		if on {
			cfg.FirstMaxKbps = 2000
		}
		travel, err := NewTravel(cfg)
		if err != nil {
			t.Fatal(err)
		}
		defer travel.Close()
		for i, far := range []*net.UDPConn{slow, quick} {
			if err := travel.AddLink(LinkEndpoint{PathID: uint8(i), Remote: far.LocalAddr().(*net.UDPAddr), Weight: 100 - 99*i}); err != nil {
				t.Fatal(err)
			}
		}
		travel.linkMu.Lock()
		travel.scheduler.SetQuickest(1, true)
		travel.linkMu.Unlock()
		go travel.Run()

		wg, err := net.DialUDP("udp4", nil, travel.LocalAddr())
		if err != nil {
			t.Fatal(err)
		}
		defer wg.Close()
		mark := append([]byte(nil), expedited...)
		mark[syscall.CmsgLen(0)] = ect1
		large := make([]byte, 1200)
		if _, _, err := wg.WriteMsgUDP(large, mark, nil); err != nil {
			t.Fatal(err)
		}
		if on {
			f, tos := nextData(t, quick)
			if f.Flags != FlagFirst || tos != 0xb8 {
				t.Fatalf("flags %#x and TOS %#x, want %#x and 0xb8", f.Flags, tos, FlagFirst)
			}
			if _, err := wg.Write(large); err != nil {
				t.Fatal(err)
			}
		}
		// Unmarked, or with the setting off, a large packet is dealt out by weight.
		if f, tos := nextData(t, slow); f.Flags != 0 || tos != 0 {
			t.Fatalf("setting %v: an ordinary packet has flags %#x and TOS %#x", on, f.Flags, tos)
		}
		want := uint64(0)
		if on {
			want = 1
		}
		if got := travel.Stats.SentFirst.Load(); got != want {
			t.Fatalf("sent_first is %d, want %d", got, want)
		}
	}
}
