package zippie

import (
	"net"
	"syscall"
	"testing"
	"time"
)

func TestALegsWriteAllocatesNothing(t *testing.T) {
	far, err := net.ListenUDP("udp4", &net.UDPAddr{IP: net.IPv4(127, 0, 0, 1)})
	if err != nil {
		t.Fatal(err)
	}
	defer far.Close()
	conn, err := net.ListenUDP("udp4", &net.UDPAddr{})
	if err != nil {
		t.Fatal(err)
	}
	l, to, packet := &link{conn: conn}, far.LocalAddr().(*net.UDPAddr), make([]byte, 1300)
	for name, write := range map[string]func(*link, []byte, *net.UDPAddr) error{"plain": writeToUDPFn, "first": writeFirst} {
		if err := write(l, packet, to); err != nil {
			t.Fatalf("%s: %v", name, err)
		}
		got := make([]byte, 2048)
		if n, err := far.Read(got); err != nil || n != len(packet) {
			t.Fatalf("%s: %d bytes came, %v", name, n, err)
		}
		if per := testing.AllocsPerRun(50, func() { _ = write(l, packet, to) }); per != 0 {
			t.Errorf("%s: %v allocations a packet", name, per)
		}
		for i := 0; i < 51; i++ {
			_, _ = far.Read(got)
		}
	}
	conn.Close()
	if err := writeToUDPFn(l, packet, to); err == nil {
		t.Error("a write on a closed leg reported success")
	}
}

// fullLeg is a bond whose first leg refuses the next frames, as a full buffer does.
func fullLeg(t *testing.T, legs, refusals int) (tr *Transport, fars []*far) {
	t.Helper()
	tr, err := New(Config{LocalBind: &net.UDPAddr{IP: net.IPv4(127, 0, 0, 1)}})
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(tr.Close)
	specs := []LinkSpec{}
	for id := 1; id <= legs; id++ {
		f := newFar(t, 7)
		fars, specs = append(fars, f), append(specs, f.spec(id, false, 50))
	}
	if _, err := tr.SyncLinks(specs); err != nil {
		t.Fatal(err)
	}
	real := writeToUDPFn
	t.Cleanup(func() { writeToUDPFn = real })
	writeToUDPFn = func(l *link, b []byte, to *net.UDPAddr) error {
		if l.ep.PathID == 1 && refusals > 0 {
			refusals--
			return syscall.EAGAIN
		}
		return real(l, b, to)
	}
	return tr, fars
}

func TestTheOnlyLegThatCarriesWaitsForRoom(t *testing.T) {
	// Nobody is held up by it, and the frame has nowhere else to go.
	for legs, over := range map[int]int{1: 0, 2: 1} {
		tr, fars := fullLeg(t, legs, 1)
		frame := Frame{Seq: 1, PathID: 1, Payload: []byte("x")}.Pack()
		if !tr.sendBuiltFrames([]byte("x"), []uint8{1}, [][]byte{frame}) {
			t.Fatalf("%d legs: the frame was lost", legs)
		}
		select {
		case <-fars[over].data:
		case <-time.After(2 * time.Second):
			t.Fatalf("%d legs: the frame did not come over leg %d", legs, over+1)
		}
		if got := tr.Stats.SendBufferFull.Load(); got != uint64(over) {
			t.Errorf("%d legs: %d frames count as refused, want %d", legs, got, over)
		}
	}
}

func TestAProbeIsTriedAgainOnAFullLeg(t *testing.T) {
	tr, fars := fullLeg(t, 2, 3)
	tr.SendKeepalives()
	select {
	case <-fars[0].any:
	case <-time.After(2 * time.Second):
		t.Fatal("the probe was given up at a buffer that had room again after 15 ms")
	}
	if got := tr.Stats.SendBufferFull.Load(); got != 0 {
		t.Errorf("%d probes count as refused, and it went out", got)
	}
}
