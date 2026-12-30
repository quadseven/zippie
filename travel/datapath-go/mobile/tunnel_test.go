package mobile

import (
	"bytes"
	"errors"
	"net"
	"os"
	"strings"
	"syscall"
	"testing"
	"time"

	"github.com/quadseven/zippie-datapath/zippie"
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

type recordedPin struct {
	path   int
	refuse error
}

func (r *recordedPin) Pin(pathID, fd int) error {
	r.path = pathID
	// Android refuses a socket that has a peer, so it is asked before any use.
	if _, err := syscall.Getpeername(fd); err != syscall.ENOTCONN {
		return errors.New("not a fresh socket")
	}
	return r.refuse
}

// Android names a network by a handle and not by an interface, so the app pins
// the socket of a leg itself. The packets must still leave on that leg.
func TestAPinnedLegIsHandedToTheAppAndCarries(t *testing.T) {
	home, err := net.ListenUDP("udp4", &net.UDPAddr{IP: net.IPv4(127, 0, 0, 1)})
	if err != nil {
		t.Fatal(err)
	}
	defer home.Close()
	c := startedClient(t)
	pin := &recordedPin{}
	if err := c.AddPinnedLink(2, "cellular", home.LocalAddr().String(), 1, pin); err != nil {
		t.Fatal(err)
	}
	if pin.path != 2 {
		t.Fatalf("the app was asked to pin path %d, want 2", pin.path)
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
	if _, _, err := home.ReadFromUDP(make([]byte, 2048)); err != nil {
		t.Fatalf("nothing left on the pinned leg: %v", err)
	}
}

// A leg that is not pinned would leave by the phone's default route, which is
// the tunnel itself.
func TestALegThatCannotBePinnedIsNoLeg(t *testing.T) {
	c := startedClient(t)
	refused := &recordedPin{refuse: errors.New("network is gone")}
	if err := c.AddPinnedLink(1, "wifi", "127.0.0.1:9", 1, refused); err == nil {
		t.Fatal("a leg came up although the app could not pin it")
	}
	if err := c.AddPinnedLink(1, "wifi", "127.0.0.1:9", 1, nil); err == nil {
		t.Fatal("a leg came up with nothing to pin it")
	}
	if legs := c.StatsJSON(); strings.Contains(legs, `"wifi"`) {
		t.Fatalf("the refused leg is in the counters: %s", legs)
	}
}

// Both apps send local_port 0. On one fixed port a client that starts while the
// one before it still closes would find the port taken.
func TestPortZeroLetsTheSystemChoose(t *testing.T) {
	const cfg = `{"local_port": 0, "client_id": 7, "key_hex": "000102030405060708090a0b0c0d0e0f"}`
	for i := 0; i < 2; i++ {
		c, err := NewClient(cfg)
		if err != nil {
			t.Fatalf("client %d: %v", i+1, err)
		}
		t.Cleanup(c.Stop)
		if c.LocalPort() == 0 {
			t.Fatal("the port that was chosen cannot be read back")
		}
	}
}

// tunnelAtHome is a started client with one leg, its tunnel, and a home end
// that has heard it and can answer.
func tunnelAtHome(t *testing.T) (c *Client, phone *os.File, home *net.UDPConn, answer func(string)) {
	t.Helper()
	home, err := net.ListenUDP("udp4", &net.UDPAddr{IP: net.IPv4(127, 0, 0, 1)})
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { home.Close() })
	c = startedClient(t)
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
	_ = home.SetReadDeadline(time.Now().Add(5 * time.Second))
	_, leg, err := home.ReadFromUDP(make([]byte, 2048))
	if err != nil {
		t.Fatal(err)
	}
	id, err := zippie.NewSealedIdentity(7, []byte{0, 1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 13, 14, 15})
	if err != nil {
		t.Fatal(err)
	}
	var seq uint64
	return c, phone, home, func(s string) {
		seq++
		frame := zippie.Frame{Seq: seq, PathID: 1, Payload: []byte(s), Epoch: 5}.AppendAs(nil, id)
		if _, err := home.WriteToUDP(frame, leg); err != nil {
			t.Fatal(err)
		}
	}
}

func phoneGets(t *testing.T, phone *os.File) string {
	t.Helper()
	buf := make([]byte, 2048)
	_ = phone.SetReadDeadline(time.Now().Add(5 * time.Second))
	n, err := phone.Read(buf)
	if err != nil {
		t.Fatalf("the phone got nothing: %v", err)
	}
	return string(buf[:n])
}

// The datapath's port belongs to the tunnel. A datagram from any other socket
// neither goes home nor changes where home's packets go.
func TestOnlyTheTunnelUsesTheLoopbackPort(t *testing.T) {
	c, phone, home, answer := tunnelAtHome(t)
	other, err := net.DialUDP("udp4", nil, &net.UDPAddr{IP: net.IPv4(127, 0, 0, 1), Port: c.LocalPort()})
	if err != nil {
		t.Fatal(err)
	}
	defer other.Close()
	if _, err := other.Write([]byte("x")); err != nil {
		t.Fatal(err)
	}
	_ = home.SetReadDeadline(time.Now().Add(300 * time.Millisecond))
	if n, _, err := home.ReadFromUDP(make([]byte, 2048)); err == nil {
		t.Fatalf("%d bytes of another socket went home", n)
	}
	answer("for the phone")
	if got := phoneGets(t, phone); got != "for the phone" {
		t.Fatalf("the phone got %q", got)
	}
	if stats := c.StatsJSON(); !strings.Contains(stats, `"local_refused":1`) {
		t.Fatalf("the refused datagram is not counted: %s", stats)
	}
}

// The iPhone moves the packets itself and names its own port, also after
// another socket has written first.
func TestSetTunnelPortTakesThePortBack(t *testing.T) {
	c := startedClient(t)
	engine := &net.UDPAddr{IP: net.IPv4(127, 0, 0, 1), Port: c.LocalPort()}
	home, err := net.ListenUDP("udp4", &net.UDPAddr{IP: net.IPv4(127, 0, 0, 1)})
	if err != nil {
		t.Fatal(err)
	}
	defer home.Close()
	if err := c.AddLink(1, "a", "", home.LocalAddr().String(), 1); err != nil {
		t.Fatal(err)
	}
	own, err := net.DialUDP("udp4", nil, engine)
	if err != nil {
		t.Fatal(err)
	}
	defer own.Close()
	other, err := net.DialUDP("udp4", nil, engine)
	if err != nil {
		t.Fatal(err)
	}
	defer other.Close()
	reaches := func(from *net.UDPConn, what string) bool {
		if _, err := from.Write([]byte(what)); err != nil {
			t.Fatal(err)
		}
		_ = home.SetReadDeadline(time.Now().Add(300 * time.Millisecond))
		_, _, err := home.ReadFromUDP(make([]byte, 2048))
		return err == nil
	}
	if !reaches(other, "first") {
		t.Fatal("before a port is named any socket is served, as on the router")
	}
	c.SetTunnelPort(own.LocalAddr().(*net.UDPAddr).Port)
	if reaches(other, "second") {
		t.Fatal("another socket is still served")
	}
	if !reaches(own, "third") {
		t.Fatal("the named socket is not served")
	}
}
