package zippie

import (
	"fmt"
	"net"
	"sync"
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
	var (
		capped, uncapped int
		capErr, uncapErr error
		wg               sync.WaitGroup
	)
	wg.Add(2)
	go func() {
		defer wg.Done()
		capped, capErr = measureRateLimitedLink(64) // 64 kbit/s = 8 KB/s
	}()
	go func() {
		defer wg.Done()
		uncapped, uncapErr = measureRateLimitedLink(0) // no limit
	}()
	wg.Wait()

	if capErr != nil {
		t.Fatalf("capped run: %v", capErr)
	}
	if uncapErr != nil {
		t.Fatalf("uncapped run: %v", uncapErr)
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
