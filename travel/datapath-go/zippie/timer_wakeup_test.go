//go:build linux || darwin

package zippie

import (
	"net"
	"runtime"
	"runtime/debug"
	"syscall"
	"testing"
	"time"
)

func voluntaryContextSwitches(t *testing.T) int64 {
	t.Helper()
	var ru syscall.Rusage
	if err := syscall.Getrusage(syscall.RUSAGE_SELF, &ru); err != nil {
		t.Fatalf("getrusage: %v", err)
	}
	return int64(ru.Nvcsw)
}

func measureIdleSwitches(t *testing.T, window time.Duration) int64 {
	t.Helper()
	time.Sleep(100 * time.Millisecond)
	before := voluntaryContextSwitches(t)
	time.Sleep(window)
	return voluntaryContextSwitches(t) - before
}

// TestIdleTransportZeroWakeups verifies that an idle Transport with zero links
// and zero packets adds fewer than 5 voluntary context switches over a 500ms
// window compared to an idle Go process baseline.
func TestIdleTransportZeroWakeups(t *testing.T) {
	const window = 500 * time.Millisecond

	tr, err := New(Config{
		LocalBind:  &net.UDPAddr{IP: net.IPv4(127, 0, 0, 1), Port: 0},
		Classifier: DefaultClassifierConfig(),
		Epoch:      1,
	})
	if err != nil {
		t.Fatalf("New: %v", err)
	}
	t.Cleanup(tr.Close)

	// New only allocates structs and binds the socket without starting goroutines.
	// Flush GC and scavengable pages once before taking the baseline so both the
	// baseline and with-transport windows run without background scavenger noise.
	runtime.GC()
	debug.FreeOSMemory()
	baseline := measureIdleSwitches(t, window)

	go tr.Run()

	// Take the minimum of up to 2 windows if the first sees transient runtime
	// noise, while an active 50 Hz ticker adds ~25 switches per 500ms window
	// (runtime noise may increase it).
	var withTransport, added int64
	for attempt := 0; attempt < 2; attempt++ {
		withTransport = measureIdleSwitches(t, window)
		added = withTransport - baseline
		if added < 5 {
			break
		}
	}

	t.Logf("voluntary context switches over %v: baseline=%d with_transport=%d added=%d",
		window, baseline, withTransport, added)
	if added >= 5 {
		t.Fatalf("idle Transport added %d voluntary context switches over %v (baseline=%d, with_transport=%d), want < 5",
			added, window, baseline, withTransport)
	}
}

// TestTimerWakeupCorrectness verifies both event-driven timer wakeup paths:
//  1. A stalled gap releases promptly at ReorderDeadline without polling.
//  2. A gate-held NACK fires immediately when a slow leg advances progressGate.
func TestTimerWakeupCorrectness(t *testing.T) {
	t.Run("stalled_gap_releases_at_reorder_deadline", func(t *testing.T) {
		const reorderDeadline = 40 * time.Millisecond
		wgConn, err := net.ListenUDP("udp4", &net.UDPAddr{IP: net.IPv4(127, 0, 0, 1), Port: 0})
		if err != nil {
			t.Fatalf("wg listen: %v", err)
		}
		t.Cleanup(func() { wgConn.Close() })

		probe, err := net.ListenUDP("udp4", &net.UDPAddr{IP: net.IPv4(127, 0, 0, 1), Port: 0})
		if err != nil {
			t.Fatalf("port probe: %v", err)
		}
		legAddr := probe.LocalAddr().(*net.UDPAddr)
		probe.Close()

		tr, err := New(Config{
			LocalBind:       &net.UDPAddr{IP: net.IPv4(127, 0, 0, 1), Port: 0},
			ReorderDeadline: reorderDeadline,
			NackDelay:       15 * time.Millisecond,
			Roam:            true,
			WGPeer:          wgConn.LocalAddr().(*net.UDPAddr),
			Classifier:      DefaultClassifierConfig(),
			Epoch:           11,
		})
		if err != nil {
			t.Fatalf("New: %v", err)
		}
		t.Cleanup(tr.Close)
		if err := tr.AddLink(LinkEndpoint{
			PathID: 0, Name: "leg0", Remote: legAddr, Weight: 100, Listen: legAddr,
		}); err != nil {
			t.Fatalf("AddLink: %v", err)
		}
		go tr.Run()

		src, err := net.DialUDP("udp4", nil, legAddr)
		if err != nil {
			t.Fatalf("DialUDP: %v", err)
		}
		t.Cleanup(func() { src.Close() })

		// Send seq 0 (in-order), read it from wgConn so the stream is anchored.
		if _, err := src.Write(Frame{Seq: 0, PathID: 0, Epoch: 11, Payload: []byte("p0")}.Pack()); err != nil {
			t.Fatalf("write seq 0: %v", err)
		}
		buf := make([]byte, 1024)
		_ = wgConn.SetReadDeadline(time.Now().Add(time.Second))
		n, _, err := wgConn.ReadFromUDP(buf)
		if err != nil || string(buf[:n]) != "p0" {
			t.Fatalf("read seq 0: n=%d err=%v", n, err)
		}

		// Send seq 2 (leaving seq 1 missing) and time how long until release.
		gapStart := time.Now()
		if _, err := src.Write(Frame{Seq: 2, PathID: 0, Epoch: 11, Payload: []byte("p2")}.Pack()); err != nil {
			t.Fatalf("write seq 2: %v", err)
		}
		_ = wgConn.SetReadDeadline(time.Now().Add(time.Second))
		n, _, err = wgConn.ReadFromUDP(buf)
		elapsed := time.Since(gapStart)
		if err != nil || string(buf[:n]) != "p2" {
			t.Fatalf("read seq 2: n=%d err=%v", n, err)
		}
		// Must not release before ReorderDeadline and must release promptly at it.
		if elapsed < reorderDeadline-2*time.Millisecond {
			t.Fatalf("gap released too early: %v < %v", elapsed, reorderDeadline)
		}
		if overshoot := elapsed - reorderDeadline; overshoot > 15*time.Millisecond {
			t.Fatalf("gap released %v after ReorderDeadline (%v), want prompt timer wakeup",
				overshoot, reorderDeadline)
		}
	})

	t.Run("gate_held_nack_fires_immediately_on_leg_progress", func(t *testing.T) {
		wgConn, err := net.ListenUDP("udp4", &net.UDPAddr{IP: net.IPv4(127, 0, 0, 1), Port: 0})
		if err != nil {
			t.Fatalf("wg listen: %v", err)
		}
		t.Cleanup(func() { wgConn.Close() })

		allocAddr := func() *net.UDPAddr {
			c, err := net.ListenUDP("udp4", &net.UDPAddr{IP: net.IPv4(127, 0, 0, 1), Port: 0})
			if err != nil {
				t.Fatalf("alloc addr: %v", err)
			}
			a := c.LocalAddr().(*net.UDPAddr)
			c.Close()
			return a
		}
		fastAddr := allocAddr()
		slowAddr := allocAddr()

		// ReorderDeadline=400ms => nackMaxDelay=240ms, NackDelay=30ms.
		tr, err := New(Config{
			LocalBind:       &net.UDPAddr{IP: net.IPv4(127, 0, 0, 1), Port: 0},
			ReorderDeadline: 400 * time.Millisecond,
			NackDelay:       30 * time.Millisecond,
			Roam:            true,
			WGPeer:          wgConn.LocalAddr().(*net.UDPAddr),
			Classifier:      DefaultClassifierConfig(),
			Epoch:           12,
		})
		if err != nil {
			t.Fatalf("New: %v", err)
		}
		t.Cleanup(tr.Close)
		if err := tr.AddLink(LinkEndpoint{
			PathID: 0, Name: "fast", Remote: fastAddr, Weight: 100, Listen: fastAddr,
		}); err != nil {
			t.Fatalf("AddLink fast: %v", err)
		}
		if err := tr.AddLink(LinkEndpoint{
			PathID: 1, Name: "slow", Remote: slowAddr, Weight: 100, Listen: slowAddr,
		}); err != nil {
			t.Fatalf("AddLink slow: %v", err)
		}
		go tr.Run()

		fastSrc, err := net.DialUDP("udp4", nil, fastAddr)
		if err != nil {
			t.Fatalf("DialUDP fast: %v", err)
		}
		t.Cleanup(func() { fastSrc.Close() })
		slowSrc, err := net.DialUDP("udp4", nil, slowAddr)
		if err != nil {
			t.Fatalf("DialUDP slow: %v", err)
		}
		t.Cleanup(func() { slowSrc.Close() })

		send := func(c *net.UDPConn, seq uint64, pathID uint8) {
			t.Helper()
			if _, err := c.Write(Frame{Seq: seq, PathID: pathID, Epoch: 12, Payload: []byte("x")}.Pack()); err != nil {
				t.Fatalf("write seq %d: %v", seq, err)
			}
		}

		// Anchor both legs: fast=0, slow=1.
		send(fastSrc, 0, 0)
		send(slowSrc, 1, 1)
		// Open gap at seq 2 via fast leg delivering seq 3.
		send(fastSrc, 3, 0)

		// Wait past NackDelay (30ms) while still well below maxDelay (240ms).
		// The NACK for seq 2 must remain gate-held because slow leg is at seq 1.
		time.Sleep(60 * time.Millisecond)
		if got := tr.StatsSnapshot()["nacks"].(map[string]uint64)["nacks_sent"]; got != 0 {
			t.Fatalf("nacks_sent = %d while slow leg holds progressGate, want 0", got)
		}

		// Now slow leg delivers seq 4, advancing progressGate past seq 2.
		// The event-driven wake must fire the NACK for seq 2 immediately.
		nackCh := make(chan uint64, 4)
		go func() {
			buf := make([]byte, 1024)
			for {
				_ = fastSrc.SetReadDeadline(time.Now().Add(time.Second))
				n, err := fastSrc.Read(buf)
				if err != nil {
					return
				}
				if f, err := Unpack(buf[:n]); err == nil && f.IsNack() {
					nackCh <- f.Seq
				}
			}
		}()

		unblockAt := time.Now()
		send(slowSrc, 4, 1)

		select {
		case seq := <-nackCh:
			latency := time.Since(unblockAt)
			if seq != 2 {
				t.Fatalf("NACKed seq %d, want 2", seq)
			}
			if latency > 30*time.Millisecond {
				t.Fatalf("NACK took %v after slow leg advanced progressGate, want immediate wakeup", latency)
			}
		case <-time.After(150 * time.Millisecond):
			t.Fatal("timed out waiting for immediate NACK after slow leg advanced progressGate")
		}
	})
}

func TestClientHomeNextDeadlineAndWake(t *testing.T) {
	t.Parallel()
	reg := NewClientRegistry()
	id, err := NewSealedIdentity(7, []byte("0123456789abcdef"))
	if err != nil {
		t.Fatalf("NewSealedIdentity: %v", err)
	}
	reg.Add(id)

	var delivered int
	home, err := NewClientHome(reg, 100, PacketHandlerFunc(func(uint32, []byte) {
		delivered++
	}))
	if err != nil {
		t.Fatalf("NewClientHome: %v", err)
	}

	now := time.Unix(2000, 0)
	home.home.now = func() time.Time { return now }

	if _, ok := home.NextDeadline(); ok {
		t.Fatal("idle ClientHome must have no deadline")
	}

	from := &net.UDPAddr{IP: net.IPv4(127, 0, 0, 1), Port: 40000}
	// In-order frame seq 0 must not signal wake or create a deadline.
	home.Accept(Frame{Seq: 0, PathID: 0, Epoch: 1, Payload: []byte("a")}.PackAs(id), from)
	if delivered != 1 {
		t.Fatalf("delivered = %d, want 1", delivered)
	}
	if _, ok := home.NextDeadline(); ok {
		t.Fatal("in-order ClientHome must have no deadline")
	}
	select {
	case <-home.Wake():
		t.Fatal("in-order frame should not signal ClientHome.Wake")
	default:
	}

	// Out-of-order frame seq 2 opens a gap at seq 1 -> signals Wake and sets deadline.
	home.Accept(Frame{Seq: 2, PathID: 0, Epoch: 1, Payload: []byte("c")}.PackAs(id), from)
	select {
	case <-home.Wake():
	default:
		t.Fatal("out-of-order frame must signal ClientHome.Wake")
	}
	dl, ok := home.NextDeadline()
	if !ok {
		t.Fatal("ClientHome must report a deadline when a gap is open")
	}
	wantDL := now.Add(DefaultNackDelay)
	if !dl.Equal(wantDL) {
		t.Fatalf("NextDeadline = %v, want %v", dl, wantDL)
	}

	// Advancing past reorder deadline and calling Tick clears the deadline.
	now = now.Add(120 * time.Millisecond)
	home.Tick()
	if delivered != 2 {
		t.Fatalf("delivered = %d after Tick, want 2", delivered)
	}
	if _, ok := home.NextDeadline(); ok {
		t.Fatal("ClientHome must have no deadline after gap is abandoned")
	}
}

func TestIdleTransportSweepsRetransmitBufferViaNextDeadline(t *testing.T) {
	t.Parallel()
	tr, err := New(Config{
		LocalBind:  &net.UDPAddr{IP: net.IPv4(127, 0, 0, 1), Port: 0},
		Classifier: DefaultClassifierConfig(),
		Epoch:      15,
	})
	if err != nil {
		t.Fatalf("New: %v", err)
	}
	t.Cleanup(tr.Close)

	// Use a short TTL so the idle timer sweep can be verified quickly.
	tr.retxMu.Lock()
	tr.retransmit.ttl = 40 * time.Millisecond
	tr.retxMu.Unlock()

	sink, err := net.ListenUDP("udp4", &net.UDPAddr{IP: net.IPv4(127, 0, 0, 1), Port: 0})
	if err != nil {
		t.Fatalf("sink listen: %v", err)
	}
	t.Cleanup(func() { sink.Close() })
	if err := tr.AddLink(LinkEndpoint{
		PathID: 1, Name: "leg1", Remote: sink.LocalAddr().(*net.UDPAddr), Weight: 100,
	}); err != nil {
		t.Fatalf("AddLink: %v", err)
	}
	go tr.Run()

	payload := []byte("idle-sweep-payload")
	wire := Frame{Seq: 1, PathID: 1, Epoch: 15, Payload: payload}.Pack()
	tr.sendBuiltFrames(payload, []uint8{1}, [][]byte{wire})

	tr.retxMu.Lock()
	initialLen := tr.retransmit.Len()
	tr.retxMu.Unlock()
	if initialLen != 1 {
		t.Fatalf("retransmit Len() = %d after send, want 1", initialLen)
	}

	deadline := time.Now().Add(500 * time.Millisecond)
	for time.Now().Before(deadline) {
		tr.retxMu.Lock()
		n := tr.retransmit.Len()
		expired := tr.retransmit.Stats.Expired
		_, hasDL := tr.retransmit.NextDeadline()
		tr.retxMu.Unlock()
		if n == 0 && expired == 1 && !hasDL {
			return
		}
		time.Sleep(5 * time.Millisecond)
	}
	tr.retxMu.Lock()
	t.Fatalf("idle Transport did not sweep RetransmitBuffer: len=%d expired=%d",
		tr.retransmit.Len(), tr.retransmit.Stats.Expired)
}

func TestClientHomeSweepsRetransmitRingViaNextDeadline(t *testing.T) {
	t.Parallel()
	reg := NewClientRegistry()
	id, err := NewSealedIdentity(9, []byte("abcdef0123456789"))
	if err != nil {
		t.Fatalf("NewSealedIdentity: %v", err)
	}
	reg.Add(id)

	home, err := NewClientHome(reg, 100, PacketHandlerFunc(func(uint32, []byte) {}))
	if err != nil {
		t.Fatalf("NewClientHome: %v", err)
	}
	now := time.Unix(3000, 0)
	home.home.now = func() time.Time { return now }

	from := &net.UDPAddr{IP: net.IPv4(127, 0, 0, 1), Port: 41000}
	home.Accept(Frame{Seq: 0, PathID: 0, Epoch: 1, Payload: []byte("hello")}.PackAs(id), from)

	if _, _, err := home.Reply(9, []byte("reply-payload")); err != nil {
		t.Fatalf("Reply: %v", err)
	}
	select {
	case <-home.Wake():
	default:
		t.Fatal("Reply into empty client retransmit ring must signal ClientHome.Wake")
	}
	dl, ok := home.NextDeadline()
	if !ok || !dl.Equal(time.Unix(3002, 0)) {
		t.Fatalf("NextDeadline = (%v, %v), want (%v, true)", dl, ok, time.Unix(3002, 0))
	}

	now = now.Add(2*time.Second + time.Millisecond)
	home.Tick()
	if _, ok := home.NextDeadline(); ok {
		t.Fatal("ClientHome must have no deadline after retransmit ring is swept")
	}
	home.home.mu.Lock()
	cs := home.home.clients[9]
	ringLen := cs.ring.Len()
	expired := cs.ring.Stats.Expired
	home.home.mu.Unlock()
	if ringLen != 0 || expired != 1 {
		t.Fatalf("client ring = (len=%d expired=%d), want (0, 1)", ringLen, expired)
	}
}
