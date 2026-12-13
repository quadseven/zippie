package main

import (
	"fmt"
	"net/netip"
	"sync"
	"time"
)

// Which phone a returning packet belongs to.
//
// THE PROBLEM. A packet read back off the TUN is a raw IP datagram from the
// internet. Nothing in it says which client's flow it answers - that
// association existed only on the way out, and has to be remembered.
//
// THE RULE. Remember by SOURCE address on the way out, look up by DESTINATION
// on the way back. A reply to 198.51.100.4 belongs to whoever sent from
// 198.51.100.4.
//
// AND WHEN IN DOUBT, DROP. An unknown destination is not routed to "the only
// client" or "the most recent one": with two phones paired that guess sends one
// person's traffic to the other person's device, which is far worse than losing
// a packet the kernel will retransmit anyway.
type ownerTable struct {
	mu           sync.RWMutex
	byIP         map[netip.Addr]entry
	perClient    map[uint32]int
	allowed      map[uint32][]netip.Prefix
	maxPerClient int
	maxEntries   int
	clock        func() time.Time
}

type entry struct {
	clientID uint32
	seen     time.Time
}

// idleTTL bounds how long an address stays associated after its phone goes
// quiet. Without it a client id would own an address forever, and a reissued
// address would deliver to whoever held it last.
const idleTTL = 10 * time.Minute

// defaultMaxEntriesPerClient and defaultMaxEntries cap ownerTable memory so a
// paired client cannot exhaust pod memory by spraying distinct source IPs.
const (
	defaultMaxEntriesPerClient = 64
	defaultMaxEntries          = 1024
)

func newOwnerTable() *ownerTable {
	return &ownerTable{
		byIP:         make(map[netip.Addr]entry),
		perClient:    make(map[uint32]int),
		maxPerClient: defaultMaxEntriesPerClient,
		maxEntries:   defaultMaxEntries,
		clock:        time.Now,
	}
}

func newOwnerTableWithAllowed(allowed map[uint32][]netip.Prefix) *ownerTable {
	o := newOwnerTable()
	cloned := make(map[uint32][]netip.Prefix, len(allowed))
	for id, prefixes := range allowed {
		cp := make([]netip.Prefix, len(prefixes))
		for i, p := range prefixes {
			if norm, err := normalizePrefix(p); err == nil {
				cp[i] = norm
			} else {
				cp[i] = p.Masked()
			}
		}
		cloned[id] = cp
	}
	o.allowed = cloned
	return o
}

// normalizePrefix canonicalizes a CIDR prefix, unmapping IPv4-mapped IPv6
// prefixes into IPv4 space and masking off host bits.
func normalizePrefix(p netip.Prefix) (netip.Prefix, error) {
	if !p.IsValid() {
		return netip.Prefix{}, fmt.Errorf("invalid prefix %q", p)
	}
	if p.Addr().Is4In6() {
		if p.Bits() < 96 {
			return netip.Prefix{}, fmt.Errorf("IPv4-mapped IPv6 prefix %s must have prefix length >= 96", p)
		}
		return netip.PrefixFrom(p.Addr().Unmap(), p.Bits()-96).Masked(), nil
	}
	return p.Masked(), nil
}

// isAllowed reports whether clientID is permitted to use src.
func (o *ownerTable) isAllowed(clientID uint32, src netip.Addr) bool {
	if o.allowed == nil {
		return true
	}
	for _, p := range o.allowed[clientID] {
		if p.Contains(src) {
			return true
		}
	}
	return false
}

// note records that clientID sends from this packet's source address.
// It returns false when the packet is malformed, outside clientID's allowed
// prefixes, conflicts with another client's active lease, or exceeds entry caps.
func (o *ownerTable) note(packet []byte, clientID uint32) bool {
	src, ok := sourceAddr(packet)
	if !ok {
		return false
	}
	if !o.isAllowed(clientID, src) {
		return false
	}

	o.mu.Lock()
	defer o.mu.Unlock()

	now := o.clock()
	if cur, exists := o.byIP[src]; exists {
		if cur.clientID == clientID {
			o.byIP[src] = entry{clientID: clientID, seen: now}
			return true
		}
		if now.Sub(cur.seen) <= idleTTL {
			// Refuse to overwrite another active client's unexpired mapping.
			return false
		}
		o.deleteLocked(src, cur.clientID)
	}

	if o.atCapLocked(clientID) {
		o.evictExpiredLocked(now)
		if o.atCapLocked(clientID) {
			return false
		}
	}

	o.byIP[src] = entry{clientID: clientID, seen: now}
	o.perClient[clientID]++
	return true
}

func (o *ownerTable) atCapLocked(clientID uint32) bool {
	return o.perClient[clientID] >= o.maxPerClient || len(o.byIP) >= o.maxEntries
}

func (o *ownerTable) deleteLocked(addr netip.Addr, clientID uint32) {
	delete(o.byIP, addr)
	if n := o.perClient[clientID]; n <= 1 {
		delete(o.perClient, clientID)
	} else {
		o.perClient[clientID] = n - 1
	}
}

func (o *ownerTable) evictExpiredLocked(now time.Time) {
	for addr, e := range o.byIP {
		if now.Sub(e.seen) > idleTTL {
			o.deleteLocked(addr, e.clientID)
		}
	}
}

// lookupReply finds the phone a returning packet belongs to, by destination.
func (o *ownerTable) lookupReply(packet []byte) (uint32, bool) {
	dst, ok := destAddr(packet)
	if !ok {
		return 0, false
	}
	o.mu.RLock()
	e, found := o.byIP[dst]
	o.mu.RUnlock()
	if !found {
		return 0, false
	}
	now := o.clock()
	if now.Sub(e.seen) > idleTTL {
		o.mu.Lock()
		if cur, still := o.byIP[dst]; still && now.Sub(cur.seen) > idleTTL {
			o.deleteLocked(dst, cur.clientID)
		}
		o.mu.Unlock()
		return 0, false
	}
	return e.clientID, true
}

func (o *ownerTable) size() int {
	o.mu.RLock()
	defer o.mu.RUnlock()
	return len(o.byIP)
}

// sourceAddr and destAddr read the addresses out of an IPv4 or IPv6 header.
//
// Hand-parsed rather than pulled from a library because this module is
// stdlib-only by design, and because the only fields needed are at fixed
// offsets in both versions. Every length is checked: these bytes came off a
// TUN, and a short read must not panic the process that every client depends
// on.

func ipVersion(p []byte) int {
	if len(p) < 1 {
		return 0
	}
	return int(p[0] >> 4)
}

func sourceAddr(p []byte) (netip.Addr, bool) {
	switch ipVersion(p) {
	case 4:
		if len(p) < 20 {
			return netip.Addr{}, false
		}
		return netip.AddrFrom4([4]byte(p[12:16])), true
	case 6:
		if len(p) < 40 {
			return netip.Addr{}, false
		}
		return netip.AddrFrom16([16]byte(p[8:24])).Unmap(), true
	}
	return netip.Addr{}, false
}

func destAddr(p []byte) (netip.Addr, bool) {
	switch ipVersion(p) {
	case 4:
		if len(p) < 20 {
			return netip.Addr{}, false
		}
		return netip.AddrFrom4([4]byte(p[16:20])), true
	case 6:
		if len(p) < 40 {
			return netip.Addr{}, false
		}
		return netip.AddrFrom16([16]byte(p[24:40])).Unmap(), true
	}
	return netip.Addr{}, false
}
