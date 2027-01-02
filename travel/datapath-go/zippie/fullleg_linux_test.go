package zippie

import (
	"net"
	"os"
	"os/exec"
	"strings"
	"testing"
	"time"
)

// slowInterface gives this network namespace an interface that carries 1 Mbit/s and
// queues the rest. What waits there counts against the send buffer of its socket, as on
// a weak Wi-Fi leg. CI runs these tests as root in a namespace of their own.
func slowInterface(t *testing.T) {
	t.Helper()
	if os.Getenv("ZIPPIE_SLOW_LEG") != "1" {
		t.Skip("needs root in a network namespace of its own, and ZIPPIE_SLOW_LEG=1")
	}
	for _, line := range []string{
		"ip link add slow type dummy",
		"ip addr add 192.0.2.1/24 dev slow",
		"ip link set slow up",
		"tc qdisc add dev slow root tbf rate 1mbit burst 10kb limit 20mb",
	} {
		words := strings.Fields(line)
		if out, err := exec.Command(words[0], words[1:]...).CombinedOutput(); err != nil {
			t.Fatalf("%s: %v: %s", line, err, out)
		}
	}
	t.Cleanup(func() { _ = exec.Command("ip", "link", "del", "slow").Run() })
}

func TestAFullLegDoesNotHoldUpTheOther(t *testing.T) {
	slowInterface(t)
	for _, first := range []bool{false, true} {
		tr, err := New(Config{LocalBind: &net.UDPAddr{IP: net.IPv4(127, 0, 0, 1)}})
		if err != nil {
			t.Fatal(err)
		}
		other := newFar(t, 7)
		if _, err := tr.SyncLinks([]LinkSpec{
			{PathID: 1, Name: "slow", Remote: "192.0.2.2:7001", Weight: 50, Healthy: true},
			other.spec(2, false, 50),
		}); err != nil {
			t.Fatal(err)
		}
		payload, flags := make([]byte, 1300), uint8(0)
		if first {
			flags = FlagFirst
		}
		longest := time.Duration(0)
		// The send buffer holds about 450 frames of this size.
		for seq := uint64(1); seq <= 1000; seq++ {
			frame := Frame{Seq: seq, PathID: 1, Payload: payload, Flags: flags}.Pack()
			start := time.Now()
			if !tr.sendBuiltFrames(payload, []uint8{1}, [][]byte{frame}) {
				t.Fatalf("frame %d was lost, with a free leg beside the full one", seq)
			}
			longest = max(longest, time.Since(start))
		}
		// At 1 Mbit/s a write that waits for room takes seconds. A busy machine, not 200 ms.
		if longest > 200*time.Millisecond {
			t.Errorf("first %v: a write held up the engine for %v", first, longest)
		}
		refused := tr.Stats.SendBufferFull.Load()
		if refused == 0 {
			t.Errorf("first %v: the buffer never filled, so this test proves nothing", first)
		}
		if p, _ := tr.scheduler.Path(1); !p.Healthy {
			t.Errorf("first %v: a full buffer took the leg out", first)
		}
		for got := uint64(0); got < refused; got++ {
			select {
			case <-other.data:
			case <-time.After(2 * time.Second):
				t.Fatalf("first %v: %d of %d refused frames came over the other leg", first, got, refused)
			}
		}
		tr.Close()
	}
}

func TestAFullLegLosesNothingWhenItCarriesAlone(t *testing.T) {
	slowInterface(t)
	tr, err := New(Config{LocalBind: &net.UDPAddr{IP: net.IPv4(127, 0, 0, 1)}})
	if err != nil {
		t.Fatal(err)
	}
	defer tr.Close()
	if _, err := tr.SyncLinks([]LinkSpec{
		{PathID: 1, Name: "slow", Remote: "192.0.2.2:7001", Weight: 50, Healthy: true},
	}); err != nil {
		t.Fatal(err)
	}
	payload := make([]byte, 1300)
	start := time.Now()
	for seq := uint64(1); seq <= 600; seq++ {
		frame := Frame{Seq: seq, PathID: 1, Payload: payload}.Pack()
		if !tr.sendBuiltFrames(payload, []uint8{1}, [][]byte{frame}) {
			t.Fatalf("frame %d was lost", seq)
		}
	}
	if took := time.Since(start); took < 200*time.Millisecond {
		t.Errorf("600 frames left in %v: the buffer never filled, so this test proves nothing", took)
	}
}
