package zippie

import (
	"bytes"
	"encoding/binary"
	"net"
	"sync"
	"sync/atomic"
	"testing"
	"time"
)

func testSealedIdentity(t testing.TB, clientID uint32) *Identity {
	t.Helper()
	key := bytes.Repeat([]byte{0x5a}, 32)
	id, err := NewSealedIdentity(clientID, key)
	if err != nil {
		t.Fatalf("NewSealedIdentity: %v", err)
	}
	return id
}

func freeUDPAddr(t testing.TB) *net.UDPAddr {
	t.Helper()
	c, err := net.ListenUDP("udp4", &net.UDPAddr{IP: net.IPv4(127, 0, 0, 1), Port: 0})
	if err != nil {
		t.Fatalf("listen: %v", err)
	}
	addr := c.LocalAddr().(*net.UDPAddr)
	c.Close()
	return addr
}

func TestSchedulerPlanCopiesIntoCallerSliceAndAllocatesSeq(t *testing.T) {
	t.Parallel()
	s := NewScheduler()
	if ids, seq, flags := s.Plan(ModeSpray, nil); len(ids) != 0 || seq != 0 || flags != 0 {
		t.Fatalf("empty scheduler Plan = (%v, %d, %d), want empty/0/0", ids, seq, flags)
	}

	s.AddPath(PathState{PathID: 1, Name: "a", Weight: 50, Healthy: true})
	s.AddPath(PathState{PathID: 2, Name: "b", Weight: 50, Healthy: true})

	buf := make([]uint8, 0, 4)
	ids1, seq1, flags1 := s.Plan(ModeDuplicate, buf)
	if len(ids1) != 2 || ids1[0] != 1 || ids1[1] != 2 || seq1 != 0 || flags1 != FlagDuplicate {
		t.Fatalf("duplicate Plan = (%v, %d, %#x), want ([1 2], 0, %#x)", ids1, seq1, flags1, FlagDuplicate)
	}

	// A subsequent Plan into a different slice must not mutate ids1.
	ids2, seq2, flags2 := s.Plan(ModeSingle, nil)
	if len(ids2) != 1 || seq2 != 1 || flags2 != 0 {
		t.Fatalf("single Plan = (%v, %d, %#x), want (len 1, 1, 0)", ids2, seq2, flags2)
	}
	if len(ids1) != 2 || ids1[0] != 1 || ids1[1] != 2 {
		t.Fatalf("ids1 was aliased and mutated to %v", ids1)
	}
}

// TestTransportConcurrentSendReceiveControlRace exercises simultaneous
// bidirectional sealed+FEC traffic across two bonded links alongside periodic
// keepalives, forced NACK loss recovery, SyncLinks weight/cap updates,
// AddLink/RemoveLink churn, and StatsSnapshot polling under -race.
func TestTransportConcurrentSendReceiveControlRace(t *testing.T) {
	t.Parallel()
	ident := testSealedIdentity(t, 7)

	homeWG, err := net.ListenUDP("udp4", &net.UDPAddr{IP: net.IPv4(127, 0, 0, 1), Port: 0})
	if err != nil {
		t.Fatalf("homeWG: %v", err)
	}
	defer homeWG.Close()
	_ = homeWG.SetReadBuffer(2 << 20)
	_ = homeWG.SetWriteBuffer(2 << 20)

	travelWG, err := net.ListenUDP("udp4", &net.UDPAddr{IP: net.IPv4(127, 0, 0, 1), Port: 0})
	if err != nil {
		t.Fatalf("travelWG: %v", err)
	}
	defer travelWG.Close()
	_ = travelWG.SetReadBuffer(2 << 20)
	_ = travelWG.SetWriteBuffer(2 << 20)

	homeAddr0 := freeUDPAddr(t)
	homeAddr1 := freeUDPAddr(t)
	churnAddr := freeUDPAddr(t)

	home, err := New(Config{
		Identity:        ident,
		Auth:            AuthRequire,
		LocalBind:       &net.UDPAddr{IP: net.IPv4(127, 0, 0, 1), Port: 0},
		ReorderDeadline: 120 * time.Millisecond,
		NackDelay:       20 * time.Millisecond,
		Roam:            true,
		WGPeer:          homeWG.LocalAddr().(*net.UDPAddr),
		Classifier:      DefaultClassifierConfig(),
		Epoch:           1001,
		FEC:             FECConfig{GroupSize: 4},
	})
	if err != nil {
		t.Fatalf("home New: %v", err)
	}
	if err := home.AddLink(LinkEndpoint{
		PathID: 0, Name: "wan0", Remote: homeAddr0, Weight: 100, Listen: homeAddr0,
	}); err != nil {
		t.Fatalf("home AddLink 0: %v", err)
	}
	if err := home.AddLink(LinkEndpoint{
		PathID: 1, Name: "wan1", Remote: homeAddr1, Weight: 80, Listen: homeAddr1,
	}); err != nil {
		t.Fatalf("home AddLink 1: %v", err)
	}

	travel, err := New(Config{
		Identity:        ident,
		Auth:            AuthRequire,
		LocalBind:       &net.UDPAddr{IP: net.IPv4(127, 0, 0, 1), Port: 0},
		ReorderDeadline: 120 * time.Millisecond,
		NackDelay:       20 * time.Millisecond,
		Roam:            false,
		WGPeer:          travelWG.LocalAddr().(*net.UDPAddr),
		Classifier:      DefaultClassifierConfig(),
		Epoch:           2002,
		FEC:             FECConfig{GroupSize: 4},
	})
	if err != nil {
		t.Fatalf("travel New: %v", err)
	}
	if err := travel.AddLink(LinkEndpoint{
		PathID: 0, Name: "leg0", Remote: homeAddr0, Weight: 100,
	}); err != nil {
		t.Fatalf("travel AddLink 0: %v", err)
	}
	if err := travel.AddLink(LinkEndpoint{
		PathID: 1, Name: "leg1", Remote: homeAddr1, Weight: 80,
	}); err != nil {
		t.Fatalf("travel AddLink 1: %v", err)
	}

	travelDone := make(chan struct{})
	homeDone := make(chan struct{})
	go func() { travel.Run(); close(travelDone) }()
	go func() { home.Run(); close(homeDone) }()

	// Prime roaming on both home links so home knows where to send downstream.
	travel.SendKeepalives()
	waitFor(t, "home links to learn roaming peers", func() bool {
		home.linkMu.RLock()
		defer home.linkMu.RUnlock()
		return home.links[0].remote.Load() != nil && home.links[1].remote.Load() != nil
	})

	stop := make(chan struct{})
	var wg sync.WaitGroup
	var homeGot, travelGot atomic.Uint64

	// Readers for both ends.
	wg.Add(2)
	go func() {
		defer wg.Done()
		buf := make([]byte, 4096)
		for {
			_ = homeWG.SetReadDeadline(time.Now().Add(50 * time.Millisecond))
			if _, _, err := homeWG.ReadFromUDP(buf); err == nil {
				homeGot.Add(1)
			}
			select {
			case <-stop:
				return
			default:
			}
		}
	}()
	go func() {
		defer wg.Done()
		buf := make([]byte, 4096)
		for {
			_ = travelWG.SetReadDeadline(time.Now().Add(50 * time.Millisecond))
			if _, _, err := travelWG.ReadFromUDP(buf); err == nil {
				travelGot.Add(1)
			}
			select {
			case <-stop:
				return
			default:
			}
		}
	}()

	// Bidirectional traffic generators (mix of small duplicated and large sprayed payloads).
	wg.Add(2)
	go func() {
		defer wg.Done()
		small := make([]byte, 120)
		large := make([]byte, 900)
		var seq uint32
		for {
			select {
			case <-stop:
				return
			default:
			}
			seq++
			p := large
			if seq%3 == 0 {
				p = small
			}
			binary.BigEndian.PutUint32(p[:4], seq)
			_, _ = travelWG.WriteToUDP(p, travel.LocalAddr())
			if seq%16 == 0 {
				time.Sleep(time.Millisecond)
			}
		}
	}()
	go func() {
		defer wg.Done()
		small := make([]byte, 120)
		large := make([]byte, 900)
		var seq uint32
		for {
			select {
			case <-stop:
				return
			default:
			}
			seq++
			p := large
			if seq%3 == 0 {
				p = small
			}
			binary.BigEndian.PutUint32(p[:4], seq)
			_, _ = homeWG.WriteToUDP(p, home.LocalAddr())
			if seq%16 == 0 {
				time.Sleep(time.Millisecond)
			}
		}
	}()

	// Periodic keepalives on both ends.
	wg.Add(1)
	go func() {
		defer wg.Done()
		for {
			select {
			case <-stop:
				return
			default:
			}
			travel.SendKeepalives()
			home.SendKeepalives()
			time.Sleep(5 * time.Millisecond)
		}
	}()

	// Forced NACKs injected onto home's link 0 to exercise answerNack concurrently.
	nackInjector, err := net.DialUDP("udp4", nil, homeAddr0)
	if err != nil {
		t.Fatalf("nackInjector: %v", err)
	}
	defer nackInjector.Close()
	wg.Add(1)
	go func() {
		defer wg.Done()
		for seq := uint64(0); ; seq++ {
			select {
			case <-stop:
				return
			default:
			}
			// Request recent sequences so RetransmitBuffer.OnNack hits both
			// answerable and unanswerable paths.
			nack := Frame{
				Seq:    seq % 64,
				PathID: 0,
				Flags:  FlagNack,
				Epoch:  2002,
			}.PackAuth(ident, AuthRequire)
			_, _ = nackInjector.Write(nack)
			time.Sleep(4 * time.Millisecond)
		}
	}()

	// SyncLinks weight/cap updates + AddLink/RemoveLink churn on a 3rd link.
	wg.Add(1)
	go func() {
		defer wg.Done()
		caps := []int{0, 50000, 100000}
		weights := []int{100, 60, 40}
		for i := 0; ; i++ {
			select {
			case <-stop:
				return
			default:
			}
			specs := []LinkSpec{
				{PathID: 0, Name: "leg0", Remote: homeAddr0.String(), Weight: weights[i%len(weights)], Healthy: true, MaxKbps: caps[i%len(caps)]},
				{PathID: 1, Name: "leg1", Remote: homeAddr1.String(), Weight: weights[(i+1)%len(weights)], Healthy: true, MaxKbps: caps[(i+1)%len(caps)]},
			}
			_, _ = travel.SyncLinks(specs)
			if i%2 == 0 {
				_ = travel.AddLink(LinkEndpoint{PathID: 2, Name: "churn", Remote: churnAddr, Weight: 10})
			} else {
				travel.RemoveLink(2)
			}
			time.Sleep(8 * time.Millisecond)
		}
	}()

	// StatsSnapshot polling on both ends.
	wg.Add(1)
	go func() {
		defer wg.Done()
		for {
			select {
			case <-stop:
				return
			default:
			}
			_ = travel.StatsSnapshot()
			_ = home.StatsSnapshot()
			time.Sleep(3 * time.Millisecond)
		}
	}()

	const minSoak = 100 * time.Millisecond
	soakStart := time.Now()
	// Wait for at least one payload each way and one NACK as a liveness gate
	// matching the post-soak nonzero assertions (evidence that bidirectional
	// data and NACK recovery paths ran during the soak; no numeric spec threshold).
	waitForWithin(t, 5*time.Second, "bidirectional traffic and NACKs", func() bool {
		return time.Since(soakStart) >= minSoak &&
			homeGot.Load() > 0 &&
			travelGot.Load() > 0 &&
			home.Stats.NacksReceived.Load() > 0
	})
	close(stop)
	wg.Wait()

	// Verify clean, deadlock-free shutdown.
	travel.Close()
	home.Close()
	select {
	case <-travelDone:
	case <-time.After(3 * time.Second):
		t.Fatal("travel.Run did not exit after Close")
	}
	select {
	case <-homeDone:
	case <-time.After(3 * time.Second):
		t.Fatal("home.Run did not exit after Close")
	}

	if homeGot.Load() == 0 {
		t.Fatal("home received 0 payloads during concurrent stress run")
	}
	if travelGot.Load() == 0 {
		t.Fatal("travel received 0 payloads during concurrent stress run")
	}
	if home.Stats.NacksReceived.Load() == 0 {
		t.Fatal("home received 0 NACKs during concurrent stress run")
	}
}

func waitForWithin(t *testing.T, timeout time.Duration, what string, cond func() bool) {
	t.Helper()
	deadline := time.Now().Add(timeout)
	for time.Now().Before(deadline) {
		if cond() {
			return
		}
		time.Sleep(5 * time.Millisecond)
	}
	t.Fatalf("timed out after %v waiting for %s", timeout, what)
}

// TestTransportSlowWriteDoesNotStallReceive verifies that a delayed WriteToUDP
// on one outbound link does not block readLink from delivering incoming frames
// on another link (or block StatsSnapshot).
func TestTransportSlowWriteDoesNotStallReceive(t *testing.T) {
	wgSink, err := net.ListenUDP("udp4", &net.UDPAddr{IP: net.IPv4(127, 0, 0, 1), Port: 0})
	if err != nil {
		t.Fatalf("wgSink: %v", err)
	}
	defer wgSink.Close()

	slowPeer := freeUDP(t)
	defer slowPeer.Close()
	fastListenAddr := freeUDPAddr(t)

	tr, err := New(Config{
		LocalBind:       &net.UDPAddr{IP: net.IPv4(127, 0, 0, 1), Port: 0},
		ReorderDeadline: 150 * time.Millisecond,
		WGPeer:          wgSink.LocalAddr().(*net.UDPAddr),
		Classifier:      ClassifierConfig{DuplicateEnabled: false},
		Epoch:           55,
	})
	if err != nil {
		t.Fatalf("New: %v", err)
	}

	// Link 1: outbound link whose WriteToUDP will block.
	if err := tr.AddLink(LinkEndpoint{
		PathID: 1, Name: "slow-cell", Remote: slowPeer.LocalAddr().(*net.UDPAddr), Weight: 100,
	}); err != nil {
		t.Fatalf("AddLink 1: %v", err)
	}
	// Link 2: inbound link (unhealthy for outbound so readLocal picks link 1).
	if err := tr.AddLink(LinkEndpoint{
		PathID: 2, Name: "fast-wifi", Remote: fastListenAddr, Weight: 10, Listen: fastListenAddr,
	}); err != nil {
		t.Fatalf("AddLink 2: %v", err)
	}
	tr.SetLinkHealth(2, false)

	tr.linkMu.RLock()
	slowConn := tr.links[1].conn
	tr.linkMu.RUnlock()

	writeStarted := make(chan struct{})
	releaseWrite := make(chan struct{})
	var blockOnce sync.Once
	origWrite := writeToUDPFn
	writeToUDPFn = func(conn *net.UDPConn, b []byte, addr *net.UDPAddr) (int, error) {
		if conn == slowConn {
			blockOnce.Do(func() {
				close(writeStarted)
				<-releaseWrite
			})
		}
		return origWrite(conn, b, addr)
	}
	t.Cleanup(func() {
		select {
		case <-releaseWrite:
		default:
			close(releaseWrite)
		}
		writeToUDPFn = origWrite
	})

	runDone := make(chan struct{})
	go func() { tr.Run(); close(runDone) }()
	defer func() {
		select {
		case <-releaseWrite:
		default:
			close(releaseWrite)
		}
		tr.Close()
		<-runDone
	}()

	// Trigger an outbound packet on link 1 and wait until WriteToUDP is blocked.
	if _, err := wgSink.WriteToUDP([]byte("outbound-slow"), tr.LocalAddr()); err != nil {
		t.Fatalf("trigger outbound: %v", err)
	}
	select {
	case <-writeStarted:
	case <-time.After(2 * time.Second):
		t.Fatal("link 1 never entered WriteToUDP")
	}

	// While link 1 is STILL blocked inside WriteToUDP, send incoming frames on
	// link 2 and verify they are delivered immediately to wgSink.
	fastSender, err := net.DialUDP("udp4", nil, fastListenAddr)
	if err != nil {
		t.Fatalf("fastSender: %v", err)
	}
	defer fastSender.Close()

	const frames = 5
	for i := uint64(0); i < frames; i++ {
		want := []byte{byte('A' + i), byte('a' + i), 'o', 'k'}
		raw := Frame{Seq: i, PathID: 2, Epoch: 77, Payload: want}.Pack()
		if _, err := fastSender.Write(raw); err != nil {
			t.Fatalf("fastSender write %d: %v", i, err)
		}
		buf := make([]byte, 64)
		_ = wgSink.SetReadDeadline(time.Now().Add(500 * time.Millisecond))
		n, _, err := wgSink.ReadFromUDP(buf)
		if err != nil {
			t.Fatalf("incoming frame %d stalled while link 1 was blocked in WriteToUDP: %v", i, err)
		}
		if !bytes.Equal(buf[:n], want) {
			t.Fatalf("frame %d payload = %q, want %q", i, buf[:n], want)
		}
	}

	// StatsSnapshot must also complete without blocking on the slow WriteToUDP.
	snapDone := make(chan struct{})
	go func() {
		_ = tr.StatsSnapshot()
		close(snapDone)
	}()
	select {
	case <-snapDone:
	case <-time.After(500 * time.Millisecond):
		t.Fatal("StatsSnapshot stalled while link 1 was blocked in WriteToUDP")
	}

	// Release the blocked WriteToUDP and confirm it finishes cleanly.
	close(releaseWrite)
	waitFor(t, "blocked outbound frame to complete", func() bool {
		return tr.Stats.Sent.Load() >= 1
	})
}
