//go:build linux && (amd64 || arm64)

package zippie

import (
	"errors"
	"net"
	"os"
	"syscall"
	"testing"
	"time"
)

// overflow fills a socket nobody reads, then counts what is missing from it.
func overflow(t *testing.T, conn *net.UDPConn) uint64 {
	t.Helper()
	// More than the largest buffer the bond asks for can hold, about 1800.
	const burst = 4000
	sender, err := net.DialUDP("udp4", nil, conn.LocalAddr().(*net.UDPAddr))
	if err != nil {
		t.Fatal(err)
	}
	defer sender.Close()
	frame := make([]byte, 1400)
	for i := 0; i < burst; i++ {
		if _, err := sender.Write(frame); err != nil {
			t.Fatal(err)
		}
	}
	held := uint64(0)
	conn.SetReadDeadline(time.Now().Add(200 * time.Millisecond))
	for {
		if _, err := conn.Read(frame); err != nil {
			if !errors.Is(err, os.ErrDeadlineExceeded) {
				t.Fatal(err)
			}
			break
		}
		held++
	}
	return burst - held
}

func TestReceiveDropsAreCountedPerSideAndOutliveTheLeg(t *testing.T) {
	loop := &net.UDPAddr{IP: net.IPv4(127, 0, 0, 1)}
	tr, err := New(Config{LocalBind: loop})
	if err != nil {
		t.Fatal(err)
	}
	defer tr.Close()
	conn, err := net.ListenUDP("udp4", loop)
	if err != nil {
		t.Fatal(err)
	}
	// Put in place by hand, because AddLink starts a reader that would empty it.
	tr.links[1] = &link{ep: LinkEndpoint{PathID: 1}, conn: conn}
	want := func(legs, local uint64) {
		t.Helper()
		got := tr.StatsSnapshot()["transport"].(map[string]uint64)
		if got["leg_receive_drops"] != legs || got["local_receive_drops"] != local {
			t.Fatalf("legs %d, local %d; want %d and %d",
				got["leg_receive_drops"], got["local_receive_drops"], legs, local)
		}
	}
	want(0, 0)
	lost := overflow(t, conn)
	if lost == 0 {
		t.Fatal("the burst fitted, so this test proves nothing")
	}
	want(lost, 0)
	// Nothing else reads this socket: only Run starts its reader, and this test
	// never calls it.
	localLost := overflow(t, tr.local)
	want(lost, localLost)
	// A leg is closed and opened again whenever its link flaps.
	tr.RemoveLink(1)
	want(lost, localLost)
}

func TestSendsLostToAFullBufferAreCounted(t *testing.T) {
	tr := newTestTransport(t)
	conn, err := net.ListenUDP("udp4", &net.UDPAddr{IP: net.IPv4(127, 0, 0, 1)})
	if err != nil {
		t.Fatal(err)
	}
	defer conn.Close()
	l := &link{ep: LinkEndpoint{PathID: 1}, conn: conn}
	l.remote.Store(conn.LocalAddr().(*net.UDPAddr))
	l.limiter.Store(NewRateLimiter(0))
	tr.links[1] = l
	tr.scheduler.AddPath(PathState{PathID: 1, Weight: 1, Healthy: true})
	real := writeToUDPFn
	defer func() { writeToUDPFn = real }()
	for _, refusal := range []error{syscall.ENOBUFS, syscall.ENETUNREACH} {
		writeToUDPFn = func(*net.UDPConn, []byte, *net.UDPAddr) (int, error) { return 0, refusal }
		tr.sendOnLink(l, []byte("frame"))
		// A full buffer empties by itself; only the other one is a leg that has gone.
		if p, _ := tr.scheduler.Path(1); p.Healthy != (refusal == syscall.ENOBUFS) {
			t.Errorf("after %v: healthy %v", refusal, p.Healthy)
		}
	}
	if all, full := tr.Stats.SendErrors.Load(), tr.Stats.SendBufferFull.Load(); all != 2 || full != 1 {
		t.Errorf("send errors %d, buffer full %d; want 2 and 1", all, full)
	}

	tr.local.Close()
	tr.deliver(conn.LocalAddr().(*net.UDPAddr), [][]byte{[]byte("one"), []byte("two")})
	if got := tr.Stats.LocalSendErrors.Load(); got != 2 {
		t.Errorf("local send errors %d, want 2", got)
	}
}
