package zippie

import (
	"fmt"
	"net"
	"testing"
	"time"
)

// THE CAP HAS TO BE WIRED, not merely written. ratelimit_test.go proves the
// bucket arithmetic; this proves a link configured with MaxKbps actually sends
// less over a real socket. Every bug this project has shipped lived in exactly
// this gap - a mechanism that was tested alone and never reached.

func measureRateLimitedLink(kbps int) (int, error) {
	peer, err := net.ListenUDP("udp4", &net.UDPAddr{IP: net.IPv4(127, 0, 0, 1)})
	if err != nil {
		return 0, fmt.Errorf("peer: %w", err)
	}
	peerDone := make(chan struct{})
	defer func() {
		peer.Close()
		<-peerDone
	}()

	received := make(chan int, 4096)
	go func() {
		defer close(peerDone)
		buf := make([]byte, 2048)
		for {
			n, _, err := peer.ReadFromUDP(buf)
			if err != nil {
				return
			}
			select {
			case received <- n:
			default:
			}
		}
	}()

	tr, err := NewTravel(TravelConfig{
		Local: &net.UDPAddr{IP: net.IPv4(127, 0, 0, 1), Port: 0},
	})
	if err != nil {
		return 0, fmt.Errorf("NewTravel: %w", err)
	}
	defer tr.Close()
	if err := tr.AddLink(LinkEndpoint{
		PathID:  1,
		Remote:  peer.LocalAddr().(*net.UDPAddr),
		Weight:  100,
		MaxKbps: kbps,
	}); err != nil {
		return 0, fmt.Errorf("AddLink: %w", err)
	}
	runDone := make(chan struct{})
	go func() {
		defer close(runDone)
		tr.Run()
	}()
	// Ensure ticker() (spawned after tr.wg.Add(2)) is running before Close can fire.
	tr.wake <- struct{}{}
	tr.wake <- struct{}{}
	defer func() {
		tr.Close()
		<-runDone
	}()

	app, err := net.ListenUDP("udp4", &net.UDPAddr{IP: net.IPv4(127, 0, 0, 1)})
	if err != nil {
		return 0, fmt.Errorf("app: %w", err)
	}
	defer app.Close()

	payload := make([]byte, 1200)
	deadline := time.Now().Add(250 * time.Millisecond)
	for time.Now().Before(deadline) {
		app.WriteToUDP(payload, tr.LocalAddr())
	}
	time.Sleep(50 * time.Millisecond)

	total := 0
	for {
		select {
		case n := <-received:
			total += n
		default:
			return total, nil
		}
	}
}

func TestACappedLinkActuallySendsLess(t *testing.T) {
	t.Parallel()
	// Two identical transports differing ONLY in the cap, measured against the
	// same offered load. An absolute byte count would be a guess about
	// scheduling; the comparison is the evidence.
	capped, err := measureRateLimitedLink(64) // 64 kbit/s = 8 KB/s
	if err != nil {
		t.Fatalf("capped run: %v", err)
	}
	uncapped, err := measureRateLimitedLink(0) // no limit
	if err != nil {
		t.Fatalf("uncapped run: %v", err)
	}
	if uncapped == 0 {
		t.Fatal("the uncapped link sent nothing; the test measured nothing")
	}
	if capped >= uncapped {
		t.Fatalf("a 64 kbit/s cap passed %d bytes against %d uncapped - the cap "+
			"is configured but not enforced", capped, uncapped)
	}
	// Sanity on the magnitude: a 64 kbit/s cap over ~0.30s should be well under
	// 20 KB even allowing a full second of burst.
	if capped > 20_000 {
		t.Errorf("a 64 kbit/s cap passed %d bytes, far more than the cap allows",
			capped)
	}
}

// An uncapped link must be untouched by any of this.
func TestAnUncappedLinkIsNotThrottled(t *testing.T) {
	t.Parallel()
	peer, err := net.ListenUDP("udp4", &net.UDPAddr{IP: net.IPv4(127, 0, 0, 1)})
	if err != nil {
		t.Fatalf("peer: %v", err)
	}
	defer peer.Close()

	tr, err := NewTravel(TravelConfig{
		Local: &net.UDPAddr{IP: net.IPv4(127, 0, 0, 1), Port: 0},
	})
	if err != nil {
		t.Fatalf("NewTravel: %v", err)
	}
	defer tr.Close()
	tr.AddLink(LinkEndpoint{PathID: 1, Remote: peer.LocalAddr().(*net.UDPAddr), Weight: 100})

	tr.linkMu.RLock()
	lim := tr.links[1].limiter.Load()
	tr.linkMu.RUnlock()
	if lim != nil {
		t.Fatal("an uncapped link was given a rate limiter")
	}
	if tr.Stats.RateLimited.Load() != 0 {
		t.Error("an uncapped link recorded rate-limited frames")
	}
}

func TestCappedLinkStillPassesProbesRepliesAndRestNoticesUnderLoad(t *testing.T) {
	t.Parallel()
	peer, err := net.ListenUDP("udp4", &net.UDPAddr{IP: net.IPv4(127, 0, 0, 1)})
	if err != nil {
		t.Fatal(err)
	}
	defer peer.Close()

	tr, err := NewTravel(TravelConfig{
		Local:         &net.UDPAddr{IP: net.IPv4(127, 0, 0, 1), Port: 0},
		TakeoverAfter: 300 * time.Millisecond,
		Epoch:         77,
	})
	if err != nil {
		t.Fatal(err)
	}
	defer tr.Close()

	if err := tr.AddLink(LinkEndpoint{
		PathID:  1,
		Name:    "capped-sim",
		Remote:  peer.LocalAddr().(*net.UDPAddr),
		Weight:  100,
		MaxKbps: 64, // 8000 bytes/s bucket
	}); err != nil {
		t.Fatal(err)
	}

	// Exhaust the data token bucket with video + voice/ACK frames, as an active
	// call does continuously (small voice/ACK frames consume the sub-MTU remainder).
	received := make(chan []byte, 256)
	go func() {
		var buf [2048]byte
		for {
			n, _, rerr := peer.ReadFromUDP(buf[:])
			if rerr != nil {
				return
			}
			cp := make([]byte, n)
			copy(cp, buf[:n])
			received <- cp
		}
	}()

	for sz := 1300; sz >= 16; sz /= 2 {
		pkt := Frame{Seq: 1, PathID: 1, Epoch: 77, Payload: make([]byte, sz)}.Pack()
		for i := 0; i < 16; i++ {
			tr.sendOn(1, pkt)
		}
	}
	time.Sleep(15 * time.Millisecond)
	for len(received) > 0 {
		<-received
	}
	for sz := 128; sz >= 8; sz /= 2 {
		pkt := Frame{Seq: 2, PathID: 1, Epoch: 77, Payload: make([]byte, sz)}.Pack()
		for i := 0; i < 8; i++ {
			tr.sendOn(1, pkt)
		}
	}

	// Immediately while the data bucket is saturated:
	// 1) Agent triggers SendKeepalives() to measure RTT/liveness on leg 1.
	tr.SendKeepalives()
	// 2) Takeover sends a 9-byte rest notice on the capped leg.
	tr.linkMu.RLock()
	l := tr.links[1]
	rest := tr.restPayloadLocked()
	tr.linkMu.RUnlock()
	tr.sendUncounted(l, rest)

	deadline := time.After(80 * time.Millisecond)
	sawProbe, sawRest := false, false
	for !(sawProbe && sawRest) {
		select {
		case raw := <-received:
			f, uerr := Unpack(raw)
			if uerr != nil || !f.IsKeepalive() {
				continue
			}
			if len(f.Payload) == 9 {
				sawRest = true
			} else {
				sawProbe = true
			}
		case <-deadline:
			t.Fatalf("saturated capped leg dropped control frames (sawProbe=%v, sawRest=%v)",
				sawProbe, sawRest)
		}
	}
}
