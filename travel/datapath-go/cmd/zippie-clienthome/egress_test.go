package main

import (
	"net/netip"
	"testing"
)

// The special-purpose ranges of RFC 6890 without its three documentation ranges,
// which these tests use as the internet, and multicast and above (RFC 5771).
// Written out here, not taken from the program, so losing one there turns red.
var privateRanges = []string{
	"0.0.0.0/8",
	"10.0.0.0/8",    // leak-guard-allow: a standard range
	"100.64.0.0/10", // leak-guard-allow: a standard range
	"127.0.0.0/8",
	"169.254.0.0/16",
	"172.16.0.0/12", // leak-guard-allow: a standard range
	"192.0.0.0/24",
	"192.88.99.0/24",
	"192.168.0.0/16", // leak-guard-allow: a standard range
	"198.18.0.0/15",
	"224.0.0.0/3",
}

// lastAddr is the highest address of an IPv4 prefix.
func lastAddr(p netip.Prefix) netip.Addr {
	b := p.Masked().Addr().As4()
	for bit := p.Bits(); bit < 32; bit++ {
		b[bit/8] |= 1 << (7 - bit%8)
	}
	return netip.AddrFrom4(b)
}

// written drives the real packet handler with one packet and reports whether
// it reached the TUN. The client may use the source, so only the destination
// can stop it.
func written(t *testing.T, own []netip.Addr, packet []byte) bool {
	t.Helper()
	owner := newOwnerTableWithAllowed(map[uint32][]netip.Prefix{
		1: {netip.MustParsePrefix("203.0.113.2/32"), netip.MustParsePrefix("2001:db8::2/128")},
	})
	tun := &recordingTUN{}
	newPacketHandler(owner, newEgress(own, map[uint32]reach{1: {internet: true}}), tun).HandlePacket(1, packet)
	return len(tun.packets) == 1
}

func toDest(dst netip.Addr) []byte {
	return ipv4([4]byte{203, 0, 113, 2}, dst.As4())
}

func TestAPhoneReachesTheInternet(t *testing.T) {
	// The addresses right outside each refused range, and one from RFC 5737.
	for _, dst := range []string{
		"198.51.100.10", "1.0.0.0", "9.255.255.255", "11.0.0.0", "100.63.255.255",
		"100.128.0.0", "126.255.255.255", "128.0.0.0", "169.253.255.255", "169.255.0.0",
		"172.15.255.255", "172.32.0.0", "191.255.255.255", "192.0.1.0",
		"192.88.98.255", "192.88.100.0", "192.167.255.255", "192.169.0.0",
		"198.17.255.255", "198.20.0.0", "223.255.255.255",
	} {
		if !written(t, nil, toDest(netip.MustParseAddr(dst))) {
			t.Errorf("%s is on the internet and was refused", dst)
		}
	}
}

func TestAPhoneReachesNothingPrivate(t *testing.T) {
	for _, raw := range privateRanges {
		p := netip.MustParsePrefix(raw)
		for _, dst := range []netip.Addr{p.Addr(), lastAddr(p)} {
			if written(t, nil, toDest(dst)) {
				t.Errorf("%s in %s reached the TUN", dst, raw)
			}
		}
	}
}

func TestAPublicAddressOfThisHostIsStillThisHost(t *testing.T) {
	own := netip.MustParseAddr("198.51.100.1")
	if written(t, []netip.Addr{own}, toDest(own)) {
		t.Error("the host's own address reached the TUN")
	}
	if !written(t, []netip.Addr{own}, toDest(own.Next())) {
		t.Error("its neighbour is on the internet and was refused")
	}
}

func TestIPv6IsRefused(t *testing.T) {
	// The apps give a phone an IPv4 address only, so home has nothing to
	// forward here. The second packet hides an internet IPv4 address in IPv6.
	src := netip.MustParseAddr("2001:db8::2").As16()
	for _, dst := range [][16]byte{
		netip.MustParseAddr("2001:db8:1::1").As16(),
		ipv4MappedV6([4]byte{198, 51, 100, 10}),
	} {
		if written(t, nil, ipv6(src, dst)) {
			t.Errorf("IPv6 to %v reached the TUN", netip.AddrFrom16(dst))
		}
	}
}

func TestARefusalIsCountedAndTakesNoLease(t *testing.T) {
	owner := newOwnerTable()
	egress := newEgress(nil, map[uint32]reach{1: {internet: true}})
	handler := newPacketHandler(owner, egress, &recordingTUN{})
	handler.HandlePacket(1, toDest(netip.MustParseAddr("127.0.0.1")))
	handler.HandlePacket(1, toDest(netip.MustParseAddr("198.51.100.10")))
	if got := egress.refused.Load(); got != 1 {
		t.Errorf("refused = %d, want 1", got)
	}
	if owner.size() != 1 {
		t.Errorf("leases = %d, want the one of the packet that went out", owner.size())
	}
}

func TestTheHostsOwnAddressesAreRead(t *testing.T) {
	own, err := ownAddrs()
	if err != nil {
		t.Fatal(err)
	}
	for _, a := range own {
		if a == netip.MustParseAddr("127.0.0.1") {
			return
		}
	}
	t.Errorf("loopback is missing from %v", own)
}

// tcp is a TCP packet from the phone to dst, as the phone's stack sends it.
func tcp(dst string) []byte {
	to := netip.MustParseAddrPort(dst)
	p := append(toDest(to.Addr())[:20:20], make([]byte, 20)...)
	p[0], p[9] = 0x45, 6 // RFC 791: version 4, five words of header; protocol TCP
	p[22], p[23] = byte(to.Port()>>8), byte(to.Port())
	return p
}

func TestAPhoneReachesOnlyWhatItsListNames(t *testing.T) {
	const page = "100.64.0.1:443" // leak-guard-allow: first address of a standard range
	listed, err := parseReach([]string{page})
	if err != nil {
		t.Fatal(err)
	}
	e := newEgress([]netip.Addr{netip.MustParseAddr("100.64.0.1")}, map[uint32]reach{1: listed}) // leak-guard-allow: as above

	change := func(f func(p []byte)) []byte {
		p := tcp(page)
		f(p)
		return p
	}
	withOptions := change(func(p []byte) { p[0] = 0x46 })

	for _, c := range []struct {
		name   string
		client uint32
		packet []byte
		want   bool
	}{
		{"the page", 1, tcp(page), true},
		{"the page, marked do-not-fragment", 1, change(func(p []byte) { p[6] = 0x40 }), true},
		{"the page, by a phone with no list", 2, tcp(page), false},
		{"another port", 1, tcp("100.64.0.1:22"), false},     // leak-guard-allow: as above
		{"another address", 1, tcp("100.64.0.2:443"), false}, // leak-guard-allow: as above
		{"the internet, which is not on the list", 1, tcp("198.51.100.10:443"), false},
		{"UDP to the page's port", 1, change(func(p []byte) { p[9] = 17 }), false},
		{"a first fragment", 1, change(func(p []byte) { p[6] = 0x20 }), false},
		{"a later fragment", 1, change(func(p []byte) { p[7] = 1 }), false},
		{"a header with options", 1, withOptions, false},
		{"cut off before the port", 1, tcp(page)[:23], false},
		{"only the ports", 1, tcp(page)[:24], true},
		{"empty", 1, nil, false},
	} {
		if got := e.allows(c.client, c.packet); got != c.want {
			t.Errorf("%s: allowed = %v, want %v", c.name, got, c.want)
		}
	}
	// Ten of the thirteen are refused.
	if got := e.refused.Load(); got != 10 {
		t.Errorf("refused = %d, want 10", got)
	}
}

func TestAListEntryThatIsNotOnePlaceIsRefused(t *testing.T) {
	for _, e := range []string{
		"", "Internet", "192.0.2.1", "192.0.2.0/24", "192.0.2.1:0", "0.0.0.0:443",
		"192.0.2.1:65536", "[2001:db8::1]:443", "page.example:443", "192.0.2.1:443 ",
	} {
		if _, err := parseReach([]string{e}); err == nil {
			t.Errorf("%q was taken", e)
		}
	}
}
