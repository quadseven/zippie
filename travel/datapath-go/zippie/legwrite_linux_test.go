package zippie

import (
	"net"
	"testing"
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
