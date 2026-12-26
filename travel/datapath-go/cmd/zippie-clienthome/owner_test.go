package main

import (
	"bytes"
	"encoding/binary"
	"net"
	"net/netip"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"

	"github.com/quadseven/zippie-datapath/zippie"
)

// Attribution of return traffic. Getting this wrong delivers one person's
// packets to another person's phone, so every case is pinned.

// ipv4 builds a minimal IPv4 header with the given addresses.
func ipv4(src, dst [4]byte) []byte {
	p := make([]byte, 20)
	p[0] = 0x45
	copy(p[12:16], src[:])
	copy(p[16:20], dst[:])
	return p
}

func ipv6(src, dst [16]byte) []byte {
	p := make([]byte, 40)
	p[0] = 0x60
	copy(p[8:24], src[:])
	copy(p[24:40], dst[:])
	return p
}

func TestAReplyGoesBackToTheSender(t *testing.T) {
	o := newOwnerTable()
	phone := [4]byte{10, 77, 0, 4}
	server := [4]byte{93, 184, 216, 34}

	o.note(ipv4(phone, server), 7)

	got, ok := o.lookupReply(ipv4(server, phone))
	if !ok || got != 7 {
		t.Fatalf("lookupReply = (%d, %v), want (7, true)", got, ok)
	}
}

// THE ONE THAT MATTERS. With two phones paired, a reply must reach the one
// that actually sent - not whichever was seen most recently.
func TestTwoPhonesDoNotReceiveEachOthersReplies(t *testing.T) {
	o := newOwnerTable()
	mine := [4]byte{10, 77, 0, 4}
	theirs := [4]byte{10, 77, 0, 5}
	server := [4]byte{93, 184, 216, 34}

	o.note(ipv4(mine, server), 7)
	o.note(ipv4(theirs, server), 8) // most recent

	got, _ := o.lookupReply(ipv4(server, mine))
	if got != 7 {
		t.Errorf("a reply for phone 7 was attributed to client %d - traffic "+
			"would go to the wrong person's device", got)
	}
	got, _ = o.lookupReply(ipv4(server, theirs))
	if got != 8 {
		t.Errorf("a reply for phone 8 was attributed to client %d", got)
	}
}

// An unknown destination must be dropped, never guessed - even when there is
// exactly one client and the guess would happen to be right.
func TestAnUnknownDestinationIsDroppedNotGuessed(t *testing.T) {
	o := newOwnerTable()
	o.note(ipv4([4]byte{10, 77, 0, 4}, [4]byte{1, 1, 1, 1}), 7)

	if _, ok := o.lookupReply(ipv4([4]byte{1, 1, 1, 1}, [4]byte{10, 77, 0, 99})); ok {
		t.Fatal("a packet for an unknown address was attributed to a client")
	}
}

// An address must not be owned forever: a reissued address would otherwise
// deliver to whoever held it last.
func TestAnIdleAssociationExpires(t *testing.T) {
	now := time.Now()
	o := newOwnerTable()
	o.clock = func() time.Time { return now }

	phone := [4]byte{10, 77, 0, 4}
	server := [4]byte{1, 1, 1, 1}
	o.note(ipv4(phone, server), 7)

	if _, ok := o.lookupReply(ipv4(server, phone)); !ok {
		t.Fatal("a fresh association was not found")
	}

	now = now.Add(idleTTL + time.Second)
	if _, ok := o.lookupReply(ipv4(server, phone)); ok {
		t.Fatal("an association survived past its idle TTL; a reissued address " +
			"would deliver to whoever held it last")
	}
	if o.size() != 0 {
		t.Errorf("the expired entry was not reclaimed (size %d)", o.size())
	}
}

func TestIPv6IsAttributedToo(t *testing.T) {
	o := newOwnerTable()
	var phone, server [16]byte
	phone[0], phone[15] = 0xfd, 0x04
	server[0], server[15] = 0x20, 0x01

	o.note(ipv6(phone, server), 7)
	got, ok := o.lookupReply(ipv6(server, phone))
	if !ok || got != 7 {
		t.Fatalf("IPv6 reply = (%d, %v), want (7, true)", got, ok)
	}
}

// These bytes come off a TUN. A short or malformed packet must be refused, not
// panic the process every client depends on.
func TestMalformedPacketsAreRefusedNotPanicked(t *testing.T) {
	o := newOwnerTable()
	for _, p := range [][]byte{
		nil,
		{},
		{0x45},           // IPv4 claim, no header
		make([]byte, 19), // one byte short of an IPv4 header
		append([]byte{0x60}, make([]byte, 10)...), // IPv6 claim, truncated
		{0xF0}, // nonsense version
	} {
		o.note(p, 7)
		if _, ok := o.lookupReply(p); ok {
			t.Errorf("a malformed packet (%d bytes) was attributed", len(p))
		}
	}
}

type recordingTUN struct {
	packets [][]byte
}

func (r *recordingTUN) Write(p []byte) (int, error) {
	cp := make([]byte, len(p))
	copy(cp, p)
	r.packets = append(r.packets, cp)
	return len(p), nil
}

func ipv4WithPayload(src, dst [4]byte, payload []byte) []byte {
	p := make([]byte, 20+len(payload))
	p[0] = 0x45
	binary.BigEndian.PutUint16(p[2:4], uint16(len(p)))
	copy(p[12:16], src[:])
	copy(p[16:20], dst[:])
	copy(p[20:], payload)
	return p
}

func ipv4MappedV6(ip4 [4]byte) [16]byte {
	var ip6 [16]byte
	ip6[10] = 0xff
	ip6[11] = 0xff
	copy(ip6[12:16], ip4[:])
	return ip6
}

// End-to-end regression test through ClientHome + newPacketHandler:
// Client 2 spoofing Client 1's source IP must be dropped before owner.note and
// tun.Write, Client 1 must retain ownership of its IP, and flooding 2000
// distinct spoofed source IPs must keep owner.size() bounded.
func TestSpoofedSourceIPRejectedAndClientRetainsOwnership(t *testing.T) {
	key1 := bytes.Repeat([]byte{0x11}, 32)
	key2 := bytes.Repeat([]byte{0x22}, 32)
	id1, err := zippie.NewSealedIdentity(1, key1)
	if err != nil {
		t.Fatalf("NewSealedIdentity(1): %v", err)
	}
	id2, err := zippie.NewSealedIdentity(2, key2)
	if err != nil {
		t.Fatalf("NewSealedIdentity(2): %v", err)
	}

	reg := zippie.NewClientRegistry()
	reg.Add(id1)
	reg.Add(id2)

	allowed := map[uint32][]netip.Prefix{
		1: {netip.MustParsePrefix("198.51.100.1/32")},
		2: {netip.MustParsePrefix("198.51.100.2/32")},
	}
	owner := newOwnerTableWithAllowed(allowed)
	tun := &recordingTUN{}

	home, err := zippie.NewClientHome(reg, 250, newPacketHandler(owner, newEgress(nil, map[uint32]reach{1: {internet: true}, 2: {internet: true}}), tun))
	if err != nil {
		t.Fatalf("NewClientHome: %v", err)
	}

	client1IP := [4]byte{198, 51, 100, 1}
	serverIP := [4]byte{203, 0, 113, 10}
	addr1 := &net.UDPAddr{IP: net.IPv4(192, 0, 2, 11), Port: 41001}
	addr2 := &net.UDPAddr{IP: net.IPv4(192, 0, 2, 12), Port: 41002}

	// Client 1 establishes ownership of 198.51.100.1.
	home.Accept((zippie.Frame{
		Seq:     1,
		Epoch:   1,
		Payload: ipv4WithPayload(client1IP, serverIP, []byte("OUTBOUND-CLIENT1")),
	}).PackAs(id1), addr1)

	if len(tun.packets) != 1 {
		t.Fatalf("tun wrote %d packets after Client 1 outbound, want 1", len(tun.packets))
	}

	// Client 2 spoofs Client 1's source IP 198.51.100.1.
	home.Accept((zippie.Frame{
		Seq:     1,
		Epoch:   1,
		Payload: ipv4WithPayload(client1IP, serverIP, []byte("SPOOF-BY-CLIENT2")),
	}).PackAs(id2), addr2)

	if len(tun.packets) != 1 {
		t.Fatalf("spoofed packet from Client 2 was written to tun (got %d packets, want 1)", len(tun.packets))
	}

	// Return packet for 198.51.100.1 must still route to Client 1, not Client 2.
	routedClient, found := owner.lookupReply(ipv4WithPayload(serverIP, client1IP, []byte("INERT-RETURN-MARKER-FOR-CLIENT1")))
	if !found || routedClient != 1 {
		t.Fatalf("lookupReply = (%d, %v), want (1, true)", routedClient, found)
	}

	// Sending 2000 distinct spoofed source IPs from Client 2 must not grow
	// owner.size() or inject packets into TUN.
	for i := 0; i < 2000; i++ {
		spoofIP := [4]byte{198, 51, byte(101 + (i >> 8)), byte(i & 0xff)}
		home.Accept((zippie.Frame{
			Seq:     uint64(i + 2),
			Epoch:   1,
			Payload: ipv4WithPayload(spoofIP, serverIP, []byte("FLOOD")),
		}).PackAs(id2), addr2)
	}

	if len(tun.packets) != 1 {
		t.Fatalf("spoofed flood wrote packets to tun (got %d, want 1)", len(tun.packets))
	}
	if owner.size() != 1 {
		t.Fatalf("owner.size() = %d after 2000 spoofed IPs, want 1", owner.size())
	}
}

// Even without a prefix allowlist, an active client's IP must not be
// overwritten by another client before idleTTL expires.
func TestActiveLeaseCannotBeOverwrittenBeforeIdleTTL(t *testing.T) {
	now := time.Now()
	o := newOwnerTable()
	o.clock = func() time.Time { return now }

	victim := [4]byte{198, 51, 100, 1}
	server := [4]byte{203, 0, 113, 1}

	if !o.note(ipv4(victim, server), 1) {
		t.Fatal("initial note for Client 1 failed")
	}
	if o.note(ipv4(victim, server), 2) {
		t.Fatal("Client 2 overwrote Client 1's active lease before idleTTL")
	}

	got, ok := o.lookupReply(ipv4(server, victim))
	if !ok || got != 1 {
		t.Fatalf("lookupReply = (%d, %v), want (1, true)", got, ok)
	}

	// Once idleTTL elapses, the expired lease may be claimed by another client.
	now = now.Add(idleTTL + time.Second)
	if !o.note(ipv4(victim, server), 2) {
		t.Fatal("Client 2 could not claim expired lease after idleTTL")
	}
	got, ok = o.lookupReply(ipv4(server, victim))
	if !ok || got != 2 {
		t.Fatalf("lookupReply after expiry = (%d, %v), want (2, true)", got, ok)
	}
}

// IPv4-mapped IPv6 addresses (::ffff:a.b.c.d) must be normalized via Unmap()
// so they cannot bypass IPv4 allowlists or collide around IPv4 leases.
func TestIPv4MappedIPv6NormalizedAndBlocked(t *testing.T) {
	victim := [4]byte{198, 51, 100, 1}
	server4 := [4]byte{203, 0, 113, 1}
	mappedVictim := ipv4MappedV6(victim)
	mappedServer := ipv4MappedV6(server4)

	allowed := map[uint32][]netip.Prefix{
		1: {netip.MustParsePrefix("198.51.100.1/32")},
		2: {netip.MustParsePrefix("198.51.100.2/32")},
	}
	o := newOwnerTableWithAllowed(allowed)

	if !o.note(ipv4(victim, server4), 1) {
		t.Fatal("Client 1 IPv4 note failed")
	}
	if o.note(ipv6(mappedVictim, mappedServer), 2) {
		t.Fatal("Client 2 bypassed allowlist with IPv4-mapped IPv6 source")
	}
	if got, ok := o.lookupReply(ipv4(server4, victim)); !ok || got != 1 {
		t.Fatalf("lookupReply = (%d, %v), want (1, true)", got, ok)
	}

	// Without allowlist, IPv4-mapped IPv6 from Client 2 must still see Client 1's
	// active IPv4 lease and refuse overwrite.
	noAllow := newOwnerTable()
	if !noAllow.note(ipv4(victim, server4), 1) {
		t.Fatal("Client 1 IPv4 note failed")
	}
	if noAllow.note(ipv6(mappedVictim, mappedServer), 2) {
		t.Fatal("Client 2 overwrote IPv4 lease via IPv4-mapped IPv6 source")
	}
	if got, ok := noAllow.lookupReply(ipv4(server4, victim)); !ok || got != 1 {
		t.Fatalf("lookupReply = (%d, %v), want (1, true)", got, ok)
	}
}

// Sending many distinct source IPs must stay bounded by per-client and global
// caps, without evicting another active client's entry, and recover after
// idleTTL via idle eviction.
func TestOwnerTableBoundedUnderManySourceIPs(t *testing.T) {
	now := time.Now()
	o := newOwnerTable()
	o.clock = func() time.Time { return now }

	client1IP := [4]byte{198, 51, 100, 1}
	server := [4]byte{203, 0, 113, 1}
	if !o.note(ipv4(client1IP, server), 1) {
		t.Fatal("Client 1 note failed")
	}

	// Client 2 floods 2000 distinct source IPs.
	for i := 0; i < 2000; i++ {
		src := [4]byte{192, 0, byte(i >> 8), byte(i & 0xff)}
		o.note(ipv4(src, server), 2)
	}

	if defaultMaxEntriesPerClient != 64 {
		t.Fatalf("defaultMaxEntriesPerClient = %d, want 64", defaultMaxEntriesPerClient)
	}

	wantSize := 65 // 1 for Client 1 + 64 per-client cap
	if o.size() != wantSize {
		t.Fatalf("owner.size() = %d, want %d (1 for Client 1 + 64 per-client cap)",
			o.size(), wantSize)
	}

	// Client 1's active entry must still be intact.
	if got, ok := o.lookupReply(ipv4(server, client1IP)); !ok || got != 1 {
		t.Fatalf("Client 1 entry lost during flood: got (%d, %v), want (1, true)", got, ok)
	}

	// Refreshing an existing IP owned by Client 2 still succeeds while at cap.
	existingClient2IP := [4]byte{192, 0, 0, 0}
	if !o.note(ipv4(existingClient2IP, server), 2) {
		t.Fatal("refreshing an already-owned IP failed while at per-client cap")
	}

	// Global cap enforcement and idle eviction recovery.
	small := newOwnerTable()
	small.clock = func() time.Time { return now }
	small.maxPerClient = 4
	small.maxEntries = 6

	for c := uint32(1); c <= 3; c++ {
		for i := 0; i < 4; i++ {
			src := [4]byte{198, 51, byte(100 + c), byte(i + 1)}
			small.note(ipv4(src, server), c)
		}
	}
	if small.size() != 6 {
		t.Fatalf("small.size() = %d, want global cap 6", small.size())
	}

	// Advance past idleTTL; idle eviction frees space for a new entry.
	now = now.Add(idleTTL + time.Second)
	fresh := [4]byte{203, 0, 113, 42}
	if !small.note(ipv4(fresh, server), 9) {
		t.Fatal("note after idleTTL did not evict expired entries")
	}
	if small.size() != 1 {
		t.Fatalf("small.size() after idle eviction = %d, want 1", small.size())
	}
}

func writeClientsFile(t *testing.T, content string) string {
	t.Helper()
	path := filepath.Join(t.TempDir(), "clients.json")
	if err := os.WriteFile(path, []byte(content), 0o600); err != nil {
		t.Fatalf("write clients file: %v", err)
	}
	return path
}

func TestLoadClientsValidation(t *testing.T) {
	// Made by `openssl ec -pubout -conv_form uncompressed` from the private
	// keys 1 and 2.
	validKey1 := "BGsX0fLhLEJH+Lzm5WOkQPJ3A32BLeszoPShOUXYmMKWT+NC4v4af5uO5+tKfA+eFivOM1drMV7Oy7ZAaDe/UfU="
	validKey2 := "BHzyexiNA09+ilI4AwS1GsPAiWnid/IbNaYLSPxHZpl4B3dVENuO0EApPZrGn3Qw27p9reY86YIpngS3nSJ4c9E="

	t.Run("valid disjoint prefixes including v6 and 4-in-6", func(t *testing.T) {
		p := writeClientsFile(t, `[
			{"id": 1, "name": "phone-a", "public_key": "`+validKey1+`", "allowed_ips": ["198.51.100.1/32", "2001:db8:1::/64"]},
			{"id": 2, "name": "phone-b", "public_key": "`+validKey2+`", "allowed_ips": ["::ffff:198.51.100.2/128"]}
		]`)
		reg, allowed, _, names, err := loadClients(p, testHomeKey(t))
		if err != nil {
			t.Fatalf("loadClients valid config: %v", err)
		}
		if reg == nil || len(names) != 2 {
			t.Fatalf("unexpected loadClients result: reg=%v names=%v", reg, names)
		}
		want1 := netip.MustParsePrefix("198.51.100.1/32")
		want2 := netip.MustParsePrefix("198.51.100.2/32")
		if len(allowed[1]) != 2 || allowed[1][0] != want1 {
			t.Fatalf("allowed[1] = %v, want first prefix %s", allowed[1], want1)
		}
		if len(allowed[2]) != 1 || allowed[2][0] != want2 {
			t.Fatalf("allowed[2] = %v, want normalized IPv4 prefix %s", allowed[2], want2)
		}
	})

	t.Run("missing allowed_ips fails closed", func(t *testing.T) {
		p := writeClientsFile(t, `[
			{"id": 1, "name": "legacy-phone", "public_key": "`+validKey1+`"}
		]`)
		if _, _, _, _, err := loadClients(p, testHomeKey(t)); err == nil {
			t.Fatal("expected error for missing allowed_ips, got nil")
		}
	})

	t.Run("invalid cidr rejected", func(t *testing.T) {
		p := writeClientsFile(t, `[
			{"id": 1, "name": "phone-a", "public_key": "`+validKey1+`", "allowed_ips": ["not-a-cidr"]}
		]`)
		if _, _, _, _, err := loadClients(p, testHomeKey(t)); err == nil {
			t.Fatal("expected error for invalid CIDR, got nil")
		}
	})

	t.Run("invalid 4-in-6 prefix shorter than 96 rejected", func(t *testing.T) {
		p := writeClientsFile(t, `[
			{"id": 1, "name": "phone-a", "public_key": "`+validKey1+`", "allowed_ips": ["::ffff:198.51.100.0/64"]}
		]`)
		if _, _, _, _, err := loadClients(p, testHomeKey(t)); err == nil {
			t.Fatal("expected error for 4-in-6 prefix shorter than /96, got nil")
		}
	})

	t.Run("overlapping prefixes across clients rejected", func(t *testing.T) {
		p := writeClientsFile(t, `[
			{"id": 1, "name": "phone-a", "public_key": "`+validKey1+`", "allowed_ips": ["198.51.100.0/24"]},
			{"id": 2, "name": "phone-b", "public_key": "`+validKey2+`", "allowed_ips": ["198.51.100.2/32"]}
		]`)
		if _, _, _, _, err := loadClients(p, testHomeKey(t)); err == nil {
			t.Fatal("expected error for overlapping allowed_ips across clients, got nil")
		}
	})

	t.Run("overlapping 4-in-6 and ipv4 across clients rejected", func(t *testing.T) {
		p := writeClientsFile(t, `[
			{"id": 1, "name": "phone-a", "public_key": "`+validKey1+`", "allowed_ips": ["198.51.100.1/32"]},
			{"id": 2, "name": "phone-b", "public_key": "`+validKey2+`", "allowed_ips": ["::ffff:198.51.100.1/128"]}
		]`)
		if _, _, _, _, err := loadClients(p, testHomeKey(t)); err == nil {
			t.Fatal("expected error for overlapping IPv4 and 4-in-6 allowed_ips across clients, got nil")
		}
	})

	t.Run("duplicate client id rejected", func(t *testing.T) {
		p := writeClientsFile(t, `[
			{"id": 1, "name": "phone-a", "public_key": "`+validKey1+`", "allowed_ips": ["198.51.100.1/32"]},
			{"id": 1, "name": "phone-b", "public_key": "`+validKey2+`", "allowed_ips": ["198.51.100.2/32"]}
		]`)
		if _, _, _, _, err := loadClients(p, testHomeKey(t)); err == nil {
			t.Fatal("expected error for duplicate client id, got nil")
		}
	})

	// Each of these is a valid record but for the one thing its name says, and
	// the error has to name that thing.
	for _, c := range []struct{ name, record, want string }{
		{"a shared secret instead of a public key",
			`{"id": 1, "name": "a", "key_hex": "00112233445566778899aabbccddeeff", "allowed_ips": ["198.51.100.1/32"]}`,
			"key_hex"},
		{"no public key",
			`{"id": 1, "name": "a", "allowed_ips": ["198.51.100.1/32"]}`,
			"not an uncompressed P-256 public key"},
		{"a public key that is not base64",
			`{"id": 1, "name": "a", "public_key": "?", "allowed_ips": ["198.51.100.1/32"]}`,
			"not base64"},
		// validKey1 with its last byte changed from f5 to f4.
		{"a point that is not on the curve",
			`{"id": 1, "name": "a", "public_key": "` + strings.TrimSuffix(validKey1, "UfU=") + `UfQ=", "allowed_ips": ["198.51.100.1/32"]}`,
			"not an uncompressed P-256 public key"},
		{"a reach entry that is not one place",
			`{"id": 1, "name": "a", "public_key": "` + validKey1 + `", "allowed_ips": ["198.51.100.1/32"], "reach": ["192.0.2.0/24"]}`,
			"reach"},
		{"the public key of another client",
			`{"id": 1, "name": "a", "public_key": "` + validKey1 + `", "allowed_ips": ["198.51.100.1/32"]},
			 {"id": 2, "name": "b", "public_key": "` + validKey1 + `", "allowed_ips": ["198.51.100.2/32"]}`,
			`has the public_key of client "a"`},
	} {
		t.Run(c.name, func(t *testing.T) {
			_, _, _, _, err := loadClients(writeClientsFile(t, "["+c.record+"]"), testHomeKey(t))
			if err == nil || !strings.Contains(err.Error(), c.want) {
				t.Fatalf("err = %v, want one that says %q", err, c.want)
			}
		})
	}

	t.Run("a second list in the file", func(t *testing.T) {
		if _, _, _, _, err := loadClients(writeClientsFile(t, "[] []"), testHomeKey(t)); err == nil {
			t.Fatal("a second list was ignored without an error")
		}
	})
}
