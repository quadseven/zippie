package zippie

import (
	"net"
	"net/netip"
	"testing"
	"time"
)

func TestNormalizeAndUDPAddrToAddrPort(t *testing.T) {
	cases := []struct {
		name string
		in   netip.AddrPort
		want string
		ok   bool
	}{
		{
			name: "ipv4",
			in:   netip.MustParseAddrPort("203.0.113.10:5000"),
			want: "203.0.113.10:5000",
			ok:   true,
		},
		{
			name: "ipv4-mapped-ipv6",
			in:   netip.MustParseAddrPort("[::ffff:203.0.113.10]:5000"),
			want: "203.0.113.10:5000",
			ok:   true,
		},
		{
			name: "ipv6-with-zone",
			in:   netip.MustParseAddrPort("[2001:db8::1%eth0]:5100"),
			want: "[2001:db8::1%eth0]:5100",
			ok:   true,
		},
		{
			name: "zero-invalid",
			in:   netip.AddrPort{},
			ok:   false,
		},
	}

	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			got := normalizeAddrPort(tc.in)
			if got.IsValid() != tc.ok {
				t.Fatalf("normalizeAddrPort(%v).IsValid() = %v, want %v", tc.in, got.IsValid(), tc.ok)
			}
			if tc.ok && got.String() != tc.want {
				t.Errorf("normalizeAddrPort(%v) = %q, want %q", tc.in, got.String(), tc.want)
			}
		})
	}

	if got := udpAddrToAddrPort(nil); got.IsValid() {
		t.Errorf("udpAddrToAddrPort(nil) = %v, want invalid", got)
	}
	if got := udpAddrToAddrPort(&net.UDPAddr{IP: net.ParseIP("203.0.113.10"), Port: -1}); got.IsValid() {
		t.Errorf("udpAddrToAddrPort(negative port) = %v, want invalid", got)
	}
	if got := udpAddrToAddrPort(&net.UDPAddr{IP: net.ParseIP("203.0.113.10"), Port: 5000}); got.String() != "203.0.113.10:5000" {
		t.Errorf("udpAddrToAddrPort(16-byte IPv4) = %q, want 203.0.113.10:5000", got.String())
	}
	if got := udpAddrToAddrPort(&net.UDPAddr{IP: net.ParseIP("2001:db8::1"), Port: 5100, Zone: "eth0"}); got.String() != "[2001:db8::1%eth0]:5100" {
		t.Errorf("udpAddrToAddrPort(IPv6+zone) = %q, want [2001:db8::1%%eth0]:5100", got.String())
	}
}

func newTestLinkTransport(t *testing.T, roam bool, initialRemote *net.UDPAddr) (*Transport, *link) {
	t.Helper()
	tr, err := New(Config{
		LocalBind: &net.UDPAddr{IP: net.IPv4(127, 0, 0, 1), Port: 0},
		Roam:      roam,
	})
	if err != nil {
		t.Fatalf("New: %v", err)
	}
	t.Cleanup(tr.Close)

	conn, err := net.ListenUDP("udp4", &net.UDPAddr{IP: net.IPv4(127, 0, 0, 1), Port: 0})
	if err != nil {
		t.Fatalf("listen link conn: %v", err)
	}
	l := &link{
		ep:         LinkEndpoint{PathID: 1, Name: "wan0", Remote: initialRemote, Weight: 100},
		conn:       conn,
		lastRemote: udpAddrToAddrPort(initialRemote),
	}
	l.remote.Store(initialRemote)
	tr.linkMu.Lock()
	tr.links[1] = l
	tr.scheduler.AddPath(PathState{PathID: 1, Name: "wan0", Weight: 100, Healthy: true})
	tr.linkRX[1] = time.Now()
	tr.linkMu.Unlock()
	l.lastRXNano.Store(time.Now().UnixNano())
	return tr, l
}

func TestCreditLinkRoamTrueHandlesIPv4UnmapZoneAndInvalid(t *testing.T) {
	tr, l := newTestLinkTransport(t, true, nil)

	// Initial discovery from IPv4.
	if !tr.creditLink(l, netip.MustParseAddrPort("203.0.113.10:5000"), 0, false) {
		t.Fatal("creditLink returned false for active link")
	}
	first := l.remote.Load()
	if first == nil || first.String() != "203.0.113.10:5000" {
		t.Fatalf("remote = %v, want 203.0.113.10:5000", first)
	}

	// Same address as IPv4-mapped IPv6 must not allocate or replace *net.UDPAddr.
	tr.creditLink(l, netip.MustParseAddrPort("[::ffff:203.0.113.10]:5000"), 0, false)
	if got := l.remote.Load(); got != first {
		t.Errorf("IPv4-mapped identical peer replaced remote pointer")
	}

	// Invalid netip.AddrPort{} must not clear or alter remote.
	tr.creditLink(l, netip.AddrPort{}, 0, false)
	if got := l.remote.Load(); got != first {
		t.Errorf("invalid AddrPort altered remote: got %v, want %v", got, first)
	}

	// Roam to IPv6 with zone, then zone-only roam.
	tr.creditLink(l, netip.MustParseAddrPort("[2001:db8::2%eth0]:5100"), 0, false)
	if got := l.remote.Load(); got == nil || got.String() != "[2001:db8::2%eth0]:5100" {
		t.Fatalf("remote after IPv6+zone roam = %v, want [2001:db8::2%%eth0]:5100", got)
	}
	tr.creditLink(l, netip.MustParseAddrPort("[2001:db8::2%eth1]:5100"), 0, false)
	if got := l.remote.Load(); got == nil || got.String() != "[2001:db8::2%eth1]:5100" {
		t.Fatalf("remote after zone-only roam = %v, want [2001:db8::2%%eth1]:5100", got)
	}
}

func TestCreditLinkRoamFalseIgnoresSourceChanges(t *testing.T) {
	initial := &net.UDPAddr{IP: net.IP{203, 0, 113, 10}, Port: 5000}
	tr, l := newTestLinkTransport(t, false, initial)

	if !tr.creditLink(l, netip.MustParseAddrPort("198.51.100.20:6000"), 0, false) {
		t.Fatal("creditLink returned false for active link")
	}
	if got := l.remote.Load(); got != initial {
		t.Errorf("Roam=false modified remote: got %v, want %v", got, initial)
	}
}

func TestCreditLinkZeroAllocsSteadyState(t *testing.T) {
	initial := &net.UDPAddr{IP: net.IP{203, 0, 113, 10}, Port: 5000}
	roamTr, roamLink := newTestLinkTransport(t, true, initial)
	v4 := netip.MustParseAddrPort("203.0.113.10:5000")
	mapped := netip.MustParseAddrPort("[::ffff:203.0.113.10]:5000")

	if allocs := testing.AllocsPerRun(100, func() {
		roamLink.lastRXNano.Store(time.Now().UnixNano())
		roamTr.creditLink(roamLink, v4, 0, false)
	}); allocs != 0 {
		t.Errorf("creditLink (Roam=true, unchanged IPv4) allocs = %v, want 0", allocs)
	}
	if allocs := testing.AllocsPerRun(100, func() {
		roamLink.lastRXNano.Store(time.Now().UnixNano())
		roamTr.creditLink(roamLink, mapped, 0, false)
	}); allocs != 0 {
		t.Errorf("creditLink (Roam=true, unchanged IPv4-mapped) allocs = %v, want 0", allocs)
	}

	fixedTr, fixedLink := newTestLinkTransport(t, false, initial)
	other := netip.MustParseAddrPort("198.51.100.20:6000")
	if allocs := testing.AllocsPerRun(100, func() {
		fixedLink.lastRXNano.Store(time.Now().UnixNano())
		fixedTr.creditLink(fixedLink, other, 0, false)
	}); allocs != 0 {
		t.Errorf("creditLink (Roam=false, different peer) allocs = %v, want 0", allocs)
	}
}

func waitForWGPeer(t *testing.T, tr *Transport, want string) *net.UDPAddr {
	t.Helper()
	deadline := time.Now().Add(2 * time.Second)
	for time.Now().Before(deadline) {
		if p := tr.wgPeer.Load(); p != nil && p.String() == want {
			return p
		}
		time.Sleep(5 * time.Millisecond)
	}
	t.Fatalf("wgPeer = %v, want %s", tr.wgPeer.Load(), want)
	return nil
}

func TestReadLocalReusesWGPeerUntilPeerChanges(t *testing.T) {
	tr, err := New(Config{
		LocalBind: &net.UDPAddr{IP: net.IPv4(127, 0, 0, 1), Port: 0},
	})
	if err != nil {
		t.Fatalf("New: %v", err)
	}
	done := make(chan struct{})
	go func() {
		tr.Run()
		close(done)
	}()
	t.Cleanup(func() {
		tr.Close()
		<-done
	})

	wg1, err := net.ListenUDP("udp4", &net.UDPAddr{IP: net.IPv4(127, 0, 0, 1), Port: 0})
	if err != nil {
		t.Fatalf("wg1 listen: %v", err)
	}
	defer wg1.Close()

	if _, err := wg1.WriteToUDP([]byte("pkt1"), tr.LocalAddr()); err != nil {
		t.Fatalf("wg1 write 1: %v", err)
	}
	firstPtr := waitForWGPeer(t, tr, wg1.LocalAddr().String())

	// Second packet from the same peer must keep the exact same *net.UDPAddr pointer.
	if _, err := wg1.WriteToUDP([]byte("pkt2"), tr.LocalAddr()); err != nil {
		t.Fatalf("wg1 write 2: %v", err)
	}
	deadline := time.Now().Add(2 * time.Second)
	for tr.Stats.NoPath.Load() < 2 && time.Now().Before(deadline) {
		time.Sleep(5 * time.Millisecond)
	}
	if tr.Stats.NoPath.Load() < 2 {
		t.Fatalf("NoPath = %d, want >= 2", tr.Stats.NoPath.Load())
	}
	if got := tr.wgPeer.Load(); got != firstPtr {
		t.Errorf("unchanged local peer replaced wgPeer pointer")
	}

	// Packet from a new local peer updates wgPeer.
	wg2, err := net.ListenUDP("udp4", &net.UDPAddr{IP: net.IPv4(127, 0, 0, 1), Port: 0})
	if err != nil {
		t.Fatalf("wg2 listen: %v", err)
	}
	defer wg2.Close()
	if _, err := wg2.WriteToUDP([]byte("pkt3"), tr.LocalAddr()); err != nil {
		t.Fatalf("wg2 write: %v", err)
	}
	waitForWGPeer(t, tr, wg2.LocalAddr().String())
}
