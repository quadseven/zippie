package zippie

import (
	"bytes"
	"errors"
	"net"
	"net/netip"
	"testing"
)

// The home end for phone clients. Every test here is about a property that,
// if broken, sends one person's traffic to another person's phone or drops it
// silently.

type capture struct {
	packets []struct {
		client uint32
		data   []byte
	}
}

func (c *capture) HandlePacket(clientID uint32, packet []byte) {
	c.packets = append(c.packets, struct {
		client uint32
		data   []byte
	}{clientID, append([]byte(nil), packet...)})
}

func addr(t *testing.T, s string) *net.UDPAddr {
	t.Helper()
	a, err := net.ResolveUDPAddr("udp", s)
	if err != nil {
		t.Fatalf("ResolveUDPAddr(%q): %v", s, err)
	}
	return a
}

func homeWith(t *testing.T, ids ...*Identity) (*ClientHome, *capture) {
	t.Helper()
	cap := &capture{}
	h, err := NewClientHome(regWith(t, ids...), 250, cap)
	if err != nil {
		t.Fatalf("NewClientHome: %v", err)
	}
	return h, cap
}

func TestAnEncryptedPacketReachesTheHandlerDecrypted(t *testing.T) {
	t.Parallel()
	id := sealedID(t, 1, "client-one-key-client-one-key-32b")
	h, cap := homeWith(t, id)
	want := []byte("an IP packet")

	h.Accept(Frame{Seq: 0, Epoch: 9, Payload: want}.PackAs(id), addr(t, "203.0.113.5:1234"))

	if len(cap.packets) != 1 {
		t.Fatalf("handler saw %d packets, want 1", len(cap.packets))
	}
	if !bytes.Equal(cap.packets[0].data, want) {
		t.Errorf("packet = %q, want %q", cap.packets[0].data, want)
	}
	if cap.packets[0].client != 1 {
		t.Errorf("attributed to client %d, want 1", cap.packets[0].client)
	}
}

// A stranger's frame must never reach the TUN. This is a public UDP port.
func TestAnUnregisteredClientNeverReachesTheHandler(t *testing.T) {
	t.Parallel()
	known := sealedID(t, 1, "client-one-key-client-one-key-32b")
	h, cap := homeWith(t, known)

	stranger := sealedID(t, 99, "stranger-key-stranger-key-stran32")
	h.Accept(Frame{Seq: 0, Payload: []byte("evil")}.PackAs(stranger), addr(t, "203.0.113.9:1"))

	if len(cap.packets) != 0 {
		t.Fatal("a packet from an unregistered client was written to the TUN")
	}
	if h.Stats().Refused == 0 {
		t.Error("the refusal was not counted")
	}
}

// THE ONE THAT MATTERS MOST. Two phones must not have their traffic mixed.
func TestTwoClientsPacketsAreAttributedSeparately(t *testing.T) {
	t.Parallel()
	a := sealedID(t, 1, "aaaa-key-aaaa-key-aaaa-key-aaaa32")
	b := sealedID(t, 2, "bbbb-key-bbbb-key-bbbb-key-bbbb32")
	h, cap := homeWith(t, a, b)

	h.Accept(Frame{Seq: 0, Epoch: 11, Payload: []byte("from-A")}.PackAs(a), addr(t, "203.0.113.1:1"))
	h.Accept(Frame{Seq: 0, Epoch: 22, Payload: []byte("from-B")}.PackAs(b), addr(t, "198.51.100.1:1"))

	if len(cap.packets) != 2 {
		t.Fatalf("handler saw %d packets, want 2", len(cap.packets))
	}
	for _, p := range cap.packets {
		want := map[uint32]string{1: "from-A", 2: "from-B"}[p.client]
		if string(p.data) != want {
			t.Errorf("client %d received %q, want %q - traffic crossed between "+
				"phones", p.client, p.data, want)
		}
	}
}

// Replies must follow a phone across carrier changes without waiting for a
// control message that may never arrive.
func TestRepliesFollowTheClientAcrossCarrierChanges(t *testing.T) {
	t.Parallel()
	id := sealedID(t, 1, "client-one-key-client-one-key-32b")
	h, _ := homeWith(t, id)

	h.Accept(Frame{Seq: 0, Epoch: 5, Payload: []byte("x")}.PackAs(id), addr(t, "203.0.113.5:1111"))
	_, to, err := h.Reply(1, []byte("reply"))
	if err != nil {
		t.Fatalf("Reply: %v", err)
	}
	if to.String() != "203.0.113.5:1111" {
		t.Fatalf("reply target = %s", to)
	}

	// The phone hands off to another carrier IP.
	h.Accept(Frame{Seq: 1, Epoch: 5, Payload: []byte("y")}.PackAs(id), addr(t, "198.51.100.7:2222"))
	_, to, err = h.Reply(1, []byte("reply"))
	if err != nil {
		t.Fatalf("Reply after roam: %v", err)
	}
	if to.String() != "198.51.100.7:2222" {
		t.Errorf("reply target = %s; replies did not follow the roam", to)
	}
}

// Reply traffic is sealed too. Home sends the phone's own inbound packets back
// over the same hostile networks.
func TestReturnTrafficIsEncrypted(t *testing.T) {
	t.Parallel()
	id := sealedID(t, 1, "client-one-key-client-one-key-32b")
	h, _ := homeWith(t, id)
	h.Accept(Frame{Seq: 0, Payload: []byte("x")}.PackAs(id), addr(t, "203.0.113.5:1"))

	secret := []byte("Set-Cookie: session=abc123")
	wire, _, err := h.Reply(1, secret)
	if err != nil {
		t.Fatalf("Reply: %v", err)
	}
	if bytes.Contains(wire, secret) {
		t.Fatal("the reply is readable on the wire")
	}

	got, err := UnpackAs(wire, id)
	if err != nil {
		t.Fatalf("client could not open the reply: %v", err)
	}
	if !bytes.Equal(got.Payload, secret) {
		t.Errorf("reply payload = %q, want %q", got.Payload, secret)
	}
}

// A reply to a phone home has never heard from has nowhere to go, and must say
// so rather than being dropped invisibly.
func TestReplyingToAnUnseenClientIsAnError(t *testing.T) {
	t.Parallel()
	id := sealedID(t, 1, "client-one-key-client-one-key-32b")
	h, _ := homeWith(t, id)

	if _, _, err := h.Reply(1, []byte("reply")); err == nil {
		t.Fatal("a reply was generated for a client with no return path")
	}
	if h.Stats().NoReturnPath == 0 {
		t.Error("the missing return path was not counted")
	}
}

// Each phone reassembles its own stream, so sequence numbers must be per
// client. A shared counter looks like massive loss to everyone.
func TestReturnSequencesArePerClient(t *testing.T) {
	t.Parallel()
	a := sealedID(t, 1, "aaaa-key-aaaa-key-aaaa-key-aaaa32")
	b := sealedID(t, 2, "bbbb-key-bbbb-key-bbbb-key-bbbb32")
	h, _ := homeWith(t, a, b)
	h.Accept(Frame{Seq: 0, Epoch: 1, Payload: []byte("x")}.PackAs(a), addr(t, "203.0.113.1:1"))
	h.Accept(Frame{Seq: 0, Epoch: 2, Payload: []byte("x")}.PackAs(b), addr(t, "198.51.100.1:1"))

	for i := 0; i < 3; i++ {
		if _, _, err := h.Reply(1, []byte("to-a")); err != nil {
			t.Fatalf("Reply a: %v", err)
		}
	}
	wire, _, err := h.Reply(2, []byte("to-b"))
	if err != nil {
		t.Fatalf("Reply b: %v", err)
	}
	f, err := UnpackAs(wire, b)
	if err != nil {
		t.Fatalf("UnpackAs: %v", err)
	}
	if f.Seq != 0 {
		t.Errorf("client B's first reply had seq %d, want 0 - the counter is "+
			"shared with client A", f.Seq)
	}
}

// A cleartext frame from a client whose identity seals must be refused - the
// downgrade guard, checked at the home boundary rather than only in the codec.
func TestACleartextFrameFromASealedClientIsRefused(t *testing.T) {
	t.Parallel()
	sealed := sealedID(t, 1, "client-one-key-client-one-key-32b")
	h, cap := homeWith(t, sealed)

	plain := NewIdentity(1, []byte("client-one-key-client-one-key-32b"))
	h.Accept(Frame{Seq: 0, Payload: []byte("cleartext")}.PackAs(plain), addr(t, "203.0.113.5:1"))

	if len(cap.packets) != 0 {
		t.Fatal("home accepted an unencrypted frame from a client that seals")
	}
}

func TestGarbageOnThePortIsCountedNotCrashed(t *testing.T) {
	t.Parallel()
	id := sealedID(t, 1, "client-one-key-client-one-key-32b")
	h, cap := homeWith(t, id)

	for _, junk := range [][]byte{nil, {0x00}, []byte("hello"), make([]byte, 2000)} {
		h.Accept(junk, addr(t, "203.0.113.5:1"))
	}
	if len(cap.packets) != 0 {
		t.Fatal("junk reached the TUN")
	}
	if h.Stats().Refused == 0 {
		t.Error("junk was not counted as refused")
	}
}

func TestClientHomeClonesCallerAddressOnAccept(t *testing.T) {
	t.Parallel()
	id := sealedID(t, 1, "client-one-key-client-one-key-32b")
	h, _ := homeWith(t, id)
	from := &net.UDPAddr{IP: net.IP{203, 0, 113, 5}, Port: 4100}

	h.Accept(Frame{Seq: 0, Epoch: 7, Payload: []byte("hi")}.PackAs(id), from)

	// Mutate the caller-owned address and backing IP slice after Accept.
	from.IP[3] = 99
	from.Port = 9999
	from.Zone = "eth9"

	_, to, err := h.Reply(1, []byte("reply"))
	if err != nil {
		t.Fatalf("Reply: %v", err)
	}
	if to.String() != "203.0.113.5:4100" {
		t.Errorf("reply target = %s, want 203.0.113.5:4100", to)
	}
	if got := h.home.ReplyTarget(1); got != "203.0.113.5:4100" {
		t.Errorf("ReplyTarget = %q, want 203.0.113.5:4100", got)
	}
}

func TestClientHomeNilFromOnAccept(t *testing.T) {
	t.Parallel()
	id := sealedID(t, 1, "client-one-key-client-one-key-32b")
	h, _ := homeWith(t, id)

	h.Accept(Frame{Seq: 0, Epoch: 7, Payload: []byte("hi")}.PackAs(id), nil)
	if _, _, err := h.Reply(1, []byte("reply")); !errors.Is(err, ErrNoReturnPath) {
		t.Fatalf("Reply err = %v, want ErrNoReturnPath", err)
	}
	if got := h.Stats().NoReturnPath; got != 1 {
		t.Errorf("NoReturnPath = %d, want 1", got)
	}
	if got := h.home.ReplyTarget(1); got != "" {
		t.Errorf("ReplyTarget = %q, want empty", got)
	}

	// A subsequent nil from must not erase a known return path.
	h.Accept(Frame{Seq: 1, Epoch: 7, Payload: []byte("a")}.PackAs(id), addr(t, "203.0.113.5:4100"))
	h.Accept(Frame{Seq: 2, Epoch: 7, Payload: []byte("b")}.PackAs(id), nil)
	_, to, err := h.Reply(1, []byte("reply"))
	if err != nil {
		t.Fatalf("Reply after nil from: %v", err)
	}
	if to.String() != "203.0.113.5:4100" {
		t.Errorf("reply target = %s, want 203.0.113.5:4100", to)
	}
}

func TestClientHomeNoteSourceEmptyAndInvalid(t *testing.T) {
	t.Parallel()
	id := sealedID(t, 1, "client-one-key-client-one-key-32b")
	h, _ := homeWith(t, id)

	h.Accept(Frame{Seq: 0, Epoch: 7, Payload: []byte("hi")}.PackAs(id), addr(t, "203.0.113.5:4100"))
	if _, _, err := h.Reply(1, []byte("cached")); err != nil {
		t.Fatalf("initial Reply: %v", err)
	}

	for _, bad := range []string{"", "not-a-udp-addr"} {
		h.home.NoteSource(1, bad)
		if got := h.home.ReplyTarget(1); got != "" {
			t.Errorf("NoteSource(%q): ReplyTarget = %q, want empty", bad, got)
		}
		if _, _, err := h.Reply(1, []byte("reply")); !errors.Is(err, ErrNoReturnPath) {
			t.Errorf("NoteSource(%q): Reply err = %v, want ErrNoReturnPath", bad, err)
		}
	}
	if got := h.Stats().NoReturnPath; got != 2 {
		t.Errorf("NoReturnPath = %d, want 2", got)
	}

	// NACK answering with cleared return path drops cleanly and counts NoReturnPath.
	if send := h.Accept(Frame{Seq: 0, Epoch: 7, Flags: FlagNack}.PackAs(id), nil); len(send) != 0 {
		t.Errorf("Accept NACK with nil return path returned %d datagrams, want 0", len(send))
	}
	if got := h.Stats().NoReturnPath; got != 3 {
		t.Errorf("NoReturnPath after NACK = %d, want 3", got)
	}
}

func TestClientHomeRoamUpdatesPortAndZone(t *testing.T) {
	t.Parallel()
	id := sealedID(t, 1, "client-one-key-client-one-key-32b")
	h, _ := homeWith(t, id)

	first := &net.UDPAddr{IP: net.ParseIP("2001:db8::1"), Port: 4100, Zone: "eth0"}
	h.Accept(Frame{Seq: 0, Epoch: 7, Payload: []byte("a")}.PackAs(id), first)

	// Port-only roam.
	second := &net.UDPAddr{IP: net.ParseIP("2001:db8::1"), Port: 4200, Zone: "eth0"}
	h.Accept(Frame{Seq: 1, Epoch: 7, Payload: []byte("b")}.PackAs(id), second)
	_, to, err := h.Reply(1, []byte("r1"))
	if err != nil {
		t.Fatalf("Reply after port roam: %v", err)
	}
	if to.String() != "[2001:db8::1%eth0]:4200" {
		t.Errorf("reply target after port roam = %s, want [2001:db8::1%%eth0]:4200", to)
	}

	// Zone-only roam.
	third := &net.UDPAddr{IP: net.ParseIP("2001:db8::1"), Port: 4200, Zone: "eth1"}
	h.Accept(Frame{Seq: 2, Epoch: 7, Payload: []byte("c")}.PackAs(id), third)
	_, to, err = h.Reply(1, []byte("r2"))
	if err != nil {
		t.Fatalf("Reply after zone roam: %v", err)
	}
	if to.String() != "[2001:db8::1%eth1]:4200" {
		t.Errorf("reply target after zone roam = %s, want [2001:db8::1%%eth1]:4200", to)
	}
}

func TestClientHomeAcceptAddrPortIPv4AndUnmap(t *testing.T) {
	t.Parallel()
	id := sealedID(t, 1, "client-one-key-client-one-key-32b")
	h, _ := homeWith(t, id)

	v4 := netip.MustParseAddrPort("203.0.113.5:4100")
	h.AcceptAddrPort(Frame{Seq: 0, Epoch: 7, Payload: []byte("a")}.PackAs(id), v4)

	_, to1, err := h.Reply(1, []byte("r1"))
	if err != nil {
		t.Fatalf("Reply after IPv4 AcceptAddrPort: %v", err)
	}
	if to1.String() != "203.0.113.5:4100" {
		t.Fatalf("reply target = %s, want 203.0.113.5:4100", to1)
	}

	// Same peer reported as IPv4-mapped IPv6 on a dual-stack socket must unmap
	// and reuse the existing *net.UDPAddr without allocating a new one.
	mappedSame := netip.MustParseAddrPort("[::ffff:203.0.113.5]:4100")
	h.AcceptAddrPort(Frame{Seq: 1, Epoch: 7, Payload: []byte("b")}.PackAs(id), mappedSame)
	_, to2, err := h.Reply(1, []byte("r2"))
	if err != nil {
		t.Fatalf("Reply after mapped same peer: %v", err)
	}
	if to2 != to1 {
		t.Errorf("mapped IPv4-in-IPv6 replaced stored *net.UDPAddr pointer")
	}

	// Roaming via an IPv4-mapped IPv6 address must store the unmapped IPv4 address.
	mappedRoam := netip.MustParseAddrPort("[::ffff:198.51.100.7]:4200")
	h.AcceptAddrPort(Frame{Seq: 2, Epoch: 7, Payload: []byte("c")}.PackAs(id), mappedRoam)
	_, to3, err := h.Reply(1, []byte("r3"))
	if err != nil {
		t.Fatalf("Reply after mapped roam: %v", err)
	}
	if to3.String() != "198.51.100.7:4200" {
		t.Errorf("reply target after mapped roam = %s, want 198.51.100.7:4200", to3)
	}
}

func TestClientHomeAcceptAddrPortIPv6ZoneRoam(t *testing.T) {
	t.Parallel()
	id := sealedID(t, 1, "client-one-key-client-one-key-32b")
	h, _ := homeWith(t, id)

	h.AcceptAddrPort(Frame{Seq: 0, Epoch: 7, Payload: []byte("a")}.PackAs(id),
		netip.MustParseAddrPort("[2001:db8::1%eth0]:4100"))
	_, to, err := h.Reply(1, []byte("r0"))
	if err != nil {
		t.Fatalf("Reply initial IPv6+zone: %v", err)
	}
	if to.String() != "[2001:db8::1%eth0]:4100" {
		t.Fatalf("reply target = %s, want [2001:db8::1%%eth0]:4100", to)
	}

	// Port-only roam preserves zone.
	h.AcceptAddrPort(Frame{Seq: 1, Epoch: 7, Payload: []byte("b")}.PackAs(id),
		netip.MustParseAddrPort("[2001:db8::1%eth0]:4200"))
	_, to, err = h.Reply(1, []byte("r1"))
	if err != nil {
		t.Fatalf("Reply after port roam: %v", err)
	}
	if to.String() != "[2001:db8::1%eth0]:4200" {
		t.Errorf("reply target after port roam = %s, want [2001:db8::1%%eth0]:4200", to)
	}

	// Zone-only roam updates zone.
	h.AcceptAddrPort(Frame{Seq: 2, Epoch: 7, Payload: []byte("c")}.PackAs(id),
		netip.MustParseAddrPort("[2001:db8::1%eth1]:4200"))
	_, to, err = h.Reply(1, []byte("r2"))
	if err != nil {
		t.Fatalf("Reply after zone roam: %v", err)
	}
	if to.String() != "[2001:db8::1%eth1]:4200" {
		t.Errorf("reply target after zone roam = %s, want [2001:db8::1%%eth1]:4200", to)
	}
}

func TestClientHomeAcceptAddrPortInvalidAndUnauthenticated(t *testing.T) {
	t.Parallel()
	id := sealedID(t, 1, "client-one-key-client-one-key-32b")
	h, _ := homeWith(t, id)

	// Unauthenticated / malformed frames must not record a return path.
	h.AcceptAddrPort([]byte("not-a-valid-frame"), netip.MustParseAddrPort("203.0.113.9:9999"))
	if h.Stats().Refused != 1 {
		t.Errorf("Refused = %d, want 1", h.Stats().Refused)
	}
	if _, _, err := h.Reply(1, []byte("r0")); !errors.Is(err, ErrNoReturnPath) {
		t.Fatalf("Reply after refused frame = %v, want ErrNoReturnPath", err)
	}

	// Zero netip.AddrPort{} leaves return path unset, matching Accept(..., nil).
	h.AcceptAddrPort(Frame{Seq: 0, Epoch: 7, Payload: []byte("a")}.PackAs(id), netip.AddrPort{})
	if _, _, err := h.Reply(1, []byte("r1")); !errors.Is(err, ErrNoReturnPath) {
		t.Fatalf("Reply after invalid AddrPort = %v, want ErrNoReturnPath", err)
	}

	// Once set, invalid AddrPort values must not clear the known return path.
	h.AcceptAddrPort(Frame{Seq: 1, Epoch: 7, Payload: []byte("b")}.PackAs(id),
		netip.MustParseAddrPort("203.0.113.5:4100"))
	h.AcceptAddrPort(Frame{Seq: 2, Epoch: 7, Payload: []byte("c")}.PackAs(id), netip.AddrPort{})
	h.AcceptAddrPort(Frame{Seq: 3, Epoch: 7, Payload: []byte("d")}.PackAs(id),
		netip.AddrPortFrom(netip.Addr{}, 4100))

	_, to, err := h.Reply(1, []byte("r2"))
	if err != nil {
		t.Fatalf("Reply after invalid AddrPort: %v", err)
	}
	if to.String() != "203.0.113.5:4100" {
		t.Errorf("reply target = %s, want 203.0.113.5:4100", to)
	}
}

// Kept serial (no t.Parallel()): testing.AllocsPerRun measures process-wide
// heap allocations and flakes if parallel tests allocate concurrently.
func TestNoteSourceAddrPortZeroAllocsAndSyncWithNoteSource(t *testing.T) {
	id := sealedID(t, 1, "client-one-key-client-one-key-32b")
	h, _ := homeWith(t, id)

	v4 := netip.MustParseAddrPort("203.0.113.5:4100")
	mapped := netip.MustParseAddrPort("[::ffff:203.0.113.5]:4100")

	// Prime the client's return path.
	h.home.noteReturnAddrPort(Frame{ClientID: 1}, v4)

	if allocs := testing.AllocsPerRun(100, func() {
		h.home.noteReturnAddrPort(Frame{ClientID: 1}, v4)
	}); allocs != 0 {
		t.Errorf("steady-state IPv4 noteReturnAddrPort allocs = %v, want 0", allocs)
	}
	if allocs := testing.AllocsPerRun(100, func() {
		h.home.noteReturnAddrPort(Frame{ClientID: 1}, mapped)
	}); allocs != 0 {
		t.Errorf("steady-state IPv4-mapped noteReturnAddrPort allocs = %v, want 0", allocs)
	}

	// Clearing via NoteSource(1, "") must also clear replyAddrPort so re-seeing
	// the same address re-establishes replyAddr.
	h.home.NoteSource(1, "")
	if got := h.home.ReplyTarget(1); got != "" {
		t.Fatalf("ReplyTarget after clear = %q, want empty", got)
	}
	h.home.noteReturnAddrPort(Frame{ClientID: 1}, v4)
	if got := h.home.ReplyTarget(1); got != "203.0.113.5:4100" {
		t.Errorf("ReplyTarget after re-learn = %q, want 203.0.113.5:4100", got)
	}
}

func BenchmarkClientHomeAcceptReply(b *testing.B) {
	id, err := NewSealedIdentity(1, []byte("client-one-key-client-one-key-32b"))
	if err != nil {
		b.Fatalf("NewSealedIdentity: %v", err)
	}
	reg := NewClientRegistry()
	reg.Add(id)
	h, err := NewClientHome(reg, 250, PacketHandlerFunc(func(uint32, []byte) {}))
	if err != nil {
		b.Fatalf("NewClientHome: %v", err)
	}
	from := &net.UDPAddr{IP: net.IP{203, 0, 113, 5}, Port: 4100}
	inWire := Frame{Seq: 0, Epoch: 7, Payload: []byte("benchmark-inbound-payload")}.PackAs(id)
	replyPayload := []byte("benchmark-outbound-payload")

	// Prime client state and return path before timing.
	h.Accept(inWire, from)

	b.ReportAllocs()
	b.ResetTimer()
	for i := 0; i < b.N; i++ {
		h.Accept(inWire, from)
		if _, _, err := h.Reply(1, replyPayload); err != nil {
			b.Fatalf("Reply: %v", err)
		}
	}
}
