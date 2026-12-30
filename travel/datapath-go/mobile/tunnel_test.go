package mobile

import (
	"bytes"
	"net"
	"os"
	"syscall"
	"testing"
	"time"
)

// fakeTunnel stands in for the descriptor of Android's VpnService: one packet
// per read and per write. It returns the app's end and the phone's end.
func fakeTunnel(t *testing.T) (appFD int, phone *os.File) {
	t.Helper()
	fds, err := syscall.Socketpair(syscall.AF_UNIX, syscall.SOCK_DGRAM, 0)
	if err != nil {
		t.Fatal(err)
	}
	if err := syscall.SetNonblock(fds[1], true); err != nil {
		t.Fatal(err)
	}
	phone = os.NewFile(uintptr(fds[1]), "phone")
	t.Cleanup(func() { phone.Close(); syscall.Close(fds[0]) })
	return fds[0], phone
}

func startedClient(t *testing.T) *Client {
	t.Helper()
	c, err := NewClient(`{"client_id": 7, "key_hex": "000102030405060708090a0b0c0d0e0f"}`)
	if err != nil {
		t.Fatal(err)
	}
	c.Start()
	t.Cleanup(c.Stop)
	return c
}

func within(t *testing.T, what string, f func()) {
	t.Helper()
	done := make(chan struct{})
	go func() { f(); close(done) }()
	select {
	case <-done:
	case <-time.After(5 * time.Second):
		t.Fatalf("%s did not return", what)
	}
}

// A packet of the phone must leave on a leg. A loop that reads and drops
// looks connected and carries nothing.
func TestAPacketOfThePhoneLeavesOnALeg(t *testing.T) {
	home, err := net.ListenUDP("udp4", &net.UDPAddr{IP: net.IPv4(127, 0, 0, 1)})
	if err != nil {
		t.Fatal(err)
	}
	defer home.Close()
	c := startedClient(t)
	if err := c.AddLink(1, "a", "", home.LocalAddr().String(), 1); err != nil {
		t.Fatal(err)
	}
	fd, phone := fakeTunnel(t)
	if err := c.AttachTunnel(fd); err != nil {
		t.Fatal(err)
	}
	if _, err := phone.Write(bytes.Repeat([]byte{0x45}, 100)); err != nil {
		t.Fatal(err)
	}
	if err := home.SetReadDeadline(time.Now().Add(5 * time.Second)); err != nil {
		t.Fatal(err)
	}
	if n, _, err := home.ReadFromUDP(make([]byte, 2048)); err != nil || n <= 100 {
		t.Fatalf("home got %d bytes, %v", n, err)
	}
}

// What the datapath hands up must reach the phone, whole and unchanged. The
// stand-in engine answers each packet, as home does.
func TestAPacketFromHomeReachesThePhone(t *testing.T) {
	engine, err := net.ListenUDP("udp4", &net.UDPAddr{IP: net.IPv4(127, 0, 0, 1)})
	if err != nil {
		t.Fatal(err)
	}
	defer engine.Close()
	fd, phone := fakeTunnel(t)
	b, err := newBridge(fd, engine.LocalAddr().(*net.UDPAddr).Port)
	if err != nil {
		t.Fatal(err)
	}
	defer b.close()
	if _, err := phone.Write([]byte("question")); err != nil {
		t.Fatal(err)
	}
	buf := make([]byte, 2048)
	if err := engine.SetReadDeadline(time.Now().Add(5 * time.Second)); err != nil {
		t.Fatal(err)
	}
	n, from, err := engine.ReadFromUDP(buf)
	if err != nil || string(buf[:n]) != "question" {
		t.Fatalf("the engine got %q, %v", buf[:n], err)
	}
	answer := bytes.Repeat([]byte{0x45, 7}, 625)
	if _, err := engine.WriteToUDP(answer, from); err != nil {
		t.Fatal(err)
	}
	if err := phone.SetReadDeadline(time.Now().Add(5 * time.Second)); err != nil {
		t.Fatal(err)
	}
	if n, err := phone.Read(buf); err != nil || !bytes.Equal(buf[:n], answer) {
		t.Fatalf("the phone got %d bytes, %v", n, err)
	}
}

// Stop ends both loops with no packet to wake them, and leaves the app's own
// descriptor open: Android closes that one itself.
func TestStopEndsTheBridgeAndLeavesTheDescriptor(t *testing.T) {
	c := startedClient(t)
	fd, _ := fakeTunnel(t)
	if err := c.AttachTunnel(fd); err != nil {
		t.Fatal(err)
	}
	within(t, "Stop", c.Stop)
	if _, err := syscall.Write(fd, []byte("x")); err != nil {
		t.Fatalf("Stop closed a descriptor that it does not own: %v", err)
	}
	if err := c.AttachTunnel(fd); err == nil {
		t.Fatal("a stopped client took a tunnel")
	}
}

func TestATunnelIsRefusedWhereItCouldCarryNothing(t *testing.T) {
	fd, _ := fakeTunnel(t)
	for _, tc := range []struct {
		name, config string
		start        bool
	}{
		{"not sealed, so the packets would leave in the clear", `{}`, true},
		{"not started", `{"client_id": 7, "key_hex": "000102030405060708090a0b0c0d0e0f"}`, false},
	} {
		t.Run(tc.name, func(t *testing.T) {
			c, err := NewClient(tc.config)
			if err != nil {
				t.Fatal(err)
			}
			defer c.Stop()
			if tc.start {
				c.Start()
			}
			if err := c.AttachTunnel(fd); err == nil {
				t.Fatal("the tunnel was taken")
			}
		})
	}
	c := startedClient(t)
	if err := c.AttachTunnel(-1); err == nil {
		t.Fatal("a descriptor that is not open was taken")
	}
	if err := c.AttachTunnel(fd); err != nil {
		t.Fatal(err)
	}
	if err := c.AttachTunnel(fd); err == nil {
		t.Fatal("a second tunnel was taken")
	}
}
