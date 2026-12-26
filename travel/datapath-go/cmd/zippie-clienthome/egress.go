package main

import (
	"encoding/binary"
	"fmt"
	"net"
	"net/netip"
	"sync/atomic"
)

// What a phone may reach is a list home keeps for it (ADR 0022). A phone without
// a list reaches nothing.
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

// reach is what one phone may send to.
type reach struct {
	internet bool
	tcp      map[netip.AddrPort]bool
}

// parseReach reads the `reach` list of a client record: the word "internet", or
// one IPv4 address and TCP port, as in "192.0.2.1:443".
func parseReach(entries []string) (reach, error) {
	r := reach{tcp: make(map[netip.AddrPort]bool, len(entries))}
	for _, e := range entries {
		if e == "internet" {
			r.internet = true
			continue
		}
		to, err := netip.ParseAddrPort(e)
		if err != nil || !to.Addr().Is4() || to.Port() == 0 || to.Addr().IsUnspecified() {
			return reach{}, fmt.Errorf("%q is neither internet nor an IPv4 address and port", e)
		}
		r.tcp[to] = true
	}
	return r, nil
}

// egress decides which packets from phones may leave through the TUN.
type egress struct {
	own     map[netip.Addr]bool
	reach   map[uint32]reach
	refused atomic.Uint64
}

// newEgress takes the host's own addresses, because a public one is still this
// host, and the list of each client.
func newEgress(own []netip.Addr, lists map[uint32]reach) *egress {
	e := &egress{own: make(map[netip.Addr]bool, len(own)), reach: lists}
	for _, a := range own {
		e.own[a] = true
	}
	return e
}

// allows reports whether clientID may send packet, and counts it if not.
func (e *egress) allows(clientID uint32, packet []byte) bool {
	r := e.reach[clientID]
	if to, ok := tcpDest(packet); ok && r.tcp[to] {
		return true
	}
	if r.internet && e.isInternet(packet) {
		return true
	}
	e.refused.Add(1)
	return false
}

// tcpDest reads the address and port a TCP packet goes to. It gives no answer
// for a fragment, whose ports may be missing or overwritten by a later one, or
// for a header with options, which can carry a route of the sender's choice.
func tcpDest(p []byte) (netip.AddrPort, bool) {
	const headerLen, tcp = 20, 6
	if len(p) < headerLen+4 || p[0] != 0x45 || p[9] != tcp {
		return netip.AddrPort{}, false
	}
	const moreFragmentsOrOffset = 0x3fff
	if binary.BigEndian.Uint16(p[6:8])&moreFragmentsOrOffset != 0 {
		return netip.AddrPort{}, false
	}
	dst, ok := destAddr(p)
	return netip.AddrPortFrom(dst, binary.BigEndian.Uint16(p[headerLen+2:headerLen+4])), ok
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
