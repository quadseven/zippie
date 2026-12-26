//go:build linux

package zippie

import (
	"context"
	"errors"
	"net"
	"syscall"
	"testing"
)

// join opens a UDP port the way a successor does, by asking before the bind.
func join(addr string) error {
	lc := net.ListenConfig{Control: func(_, _ string, c syscall.RawConn) error {
		var serr error
		err := c.Control(func(fd uintptr) {
			serr = syscall.SetsockoptInt(int(fd), syscall.SOL_SOCKET, soReusePort(), 1)
		})
		if err != nil {
			return err
		}
		return serr
	}}
	pc, err := lc.ListenPacket(context.Background(), "udp4", addr)
	if err != nil {
		return err
	}
	return pc.Close()
}

func TestASuccessorCanJoinEveryPortOfARunningEngine(t *testing.T) {
	loopback := &net.UDPAddr{IP: net.IPv4(127, 0, 0, 1)}
	tr, err := NewTravel(TravelConfig{Local: loopback})
	if err != nil {
		t.Fatal(err)
	}
	defer tr.Close()
	if err := tr.AddLink(LinkEndpoint{PathID: 3, Name: "leg", Weight: 1, Remote: loopback}); err != nil {
		t.Fatal(err)
	}
	tr.linkMu.RLock()
	leg := tr.links[3].conn.LocalAddr().String()
	tr.linkMu.RUnlock()

	for name, addr := range map[string]string{"tunnel side": tr.LocalAddr().String(), "leg": leg} {
		if err := join(addr); err != nil {
			t.Errorf("%s: a successor cannot join: %v", name, err)
		}
	}
}

// Two engines that share a port without a filter take packets from each other, so a
// second one started by mistake must be refused.
func TestASecondEngineStartedByMistakeIsRefused(t *testing.T) {
	first, err := NewTravel(TravelConfig{Local: &net.UDPAddr{IP: net.IPv4(127, 0, 0, 1)}})
	if err != nil {
		t.Fatal(err)
	}
	defer first.Close()
	second, err := NewTravel(TravelConfig{Local: first.LocalAddr()})
	if err == nil {
		second.Close()
	}
	if !errors.Is(err, syscall.EADDRINUSE) {
		t.Fatalf("a second engine on the same port: %v, want address already in use", err)
	}
}
