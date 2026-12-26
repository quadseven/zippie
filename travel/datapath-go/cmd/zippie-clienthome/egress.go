package main

import (
	"fmt"
	"net"
	"net/netip"
	"sync/atomic"
)

// A phone reaches the internet from home, and nothing else. ADR 0022 makes home
// the place that decides what each phone may reach beyond that; until such a
// list exists, no phone has an entry on it.
//
// Checked here and not by the host's packet filter: what is never written to
// the TUN cannot be forwarded, whatever routes and rules the host carries.

// notInternet is the special-purpose ranges of RFC 6890, and multicast and above.
// Its three documentation ranges are left out: no network carries them.
var notInternet = []netip.Prefix{
	netip.MustParsePrefix("0.0.0.0/8"),
	netip.MustParsePrefix("10.0.0.0/8"),    // leak-guard-allow: a standard range
	netip.MustParsePrefix("100.64.0.0/10"), // leak-guard-allow: a standard range
	netip.MustParsePrefix("127.0.0.0/8"),
	netip.MustParsePrefix("169.254.0.0/16"),
	netip.MustParsePrefix("172.16.0.0/12"), // leak-guard-allow: a standard range
	netip.MustParsePrefix("192.0.0.0/24"),
	netip.MustParsePrefix("192.88.99.0/24"),
	netip.MustParsePrefix("192.168.0.0/16"), // leak-guard-allow: a standard range
	netip.MustParsePrefix("198.18.0.0/15"),
	netip.MustParsePrefix("224.0.0.0/3"),
}

// egress decides which packets from phones may leave through the TUN.
type egress struct {
	own     map[netip.Addr]bool
	refused atomic.Uint64
}

// newEgress takes the host's own addresses: a public one is still this host.
func newEgress(own []netip.Addr) *egress {
	e := &egress{own: make(map[netip.Addr]bool, len(own))}
	for _, a := range own {
		e.own[a] = true
	}
	return e
}

// allows reports whether packet goes to the internet, and counts it if not.
func (e *egress) allows(packet []byte) bool {
	if e.isInternet(packet) {
		return true
	}
	e.refused.Add(1)
	return false
}

func (e *egress) isInternet(packet []byte) bool {
	// The apps give a phone an IPv4 address only, so there is no IPv6 to carry.
	if ipVersion(packet) != 4 {
		return false
	}
	dst, ok := destAddr(packet)
	if !ok || e.own[dst] {
		return false
	}
	for _, p := range notInternet {
		if p.Contains(dst) {
			return false
		}
	}
	return true
}

// ownAddrs lists the addresses this host holds now. The pod shares the host's
// network, so these are the host's.
func ownAddrs() ([]netip.Addr, error) {
	addrs, err := net.InterfaceAddrs()
	if err != nil {
		return nil, fmt.Errorf("read this host's addresses: %w", err)
	}
	own := make([]netip.Addr, 0, len(addrs))
	for _, a := range addrs {
		p, err := netip.ParsePrefix(a.String())
		if err != nil {
			return nil, fmt.Errorf("read this host's address %s: %w", a, err)
		}
		own = append(own, p.Addr().Unmap())
	}
	return own, nil
}
