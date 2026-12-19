package zippie

import (
	"bytes"
	"fmt"
	"sync"
	"testing"
)

// Wire v3: client identity and an authenticated header, in ONE migration.
//
// ADR 0022 decided these ship together rather than as two format changes.
// v2 is unauthenticated and single-client; v3 adds a client id so home can
// tell peers apart, and a MAC so an id cannot simply be claimed. Doing them
// separately would mean two flag days on a link that has to keep carrying
// traffic through both.

func TestV2FramesStillPackAndParseUnchanged(t *testing.T) {
	t.Parallel()
	// The Python home end speaks v2 and nothing about that may move. The
	// golden-vector tests cover the exact bytes; this covers the round trip
	// staying on v2 when no identity is configured.
	f := Frame{Seq: 42, Epoch: 7, PathID: 3, Flags: FlagKeepalive, Payload: []byte("hi")}
	raw := f.Pack()
	if raw[2] != 2 {
		t.Fatalf("wire version = %d, want 2 when no identity is configured", raw[2])
	}
	if len(raw) != HeaderLen+2 {
		t.Fatalf("len = %d, want %d", len(raw), HeaderLen+2)
	}
	got, err := Unpack(raw)
	if err != nil {
		t.Fatalf("unpack: %v", err)
	}
	if got.Seq != 42 || got.Epoch != 7 || got.PathID != 3 || !got.IsKeepalive() {
		t.Fatalf("round trip lost fields: %+v", got)
	}
}

func TestV3CarriesTheClientIdAndRoundTrips(t *testing.T) {
	t.Parallel()
	id := NewIdentity(0xA1B2C3D4, []byte("a-32-byte-key-for-hmac-sha256!!!"))
	f := Frame{Seq: 99, Epoch: 5, PathID: 1, Payload: []byte("payload")}

	raw := f.PackAs(id)
	if raw[2] != 3 {
		t.Fatalf("wire version = %d, want 3", raw[2])
	}

	got, err := UnpackAs(raw, id)
	if err != nil {
		t.Fatalf("unpack v3: %v", err)
	}
	if got.ClientID != 0xA1B2C3D4 {
		t.Errorf("client id = %#x, want 0xa1b2c3d4", got.ClientID)
	}
	if got.Seq != 99 || got.Epoch != 5 || got.PathID != 1 {
		t.Errorf("round trip lost fields: %+v", got)
	}
	if !bytes.Equal(got.Payload, []byte("payload")) {
		t.Errorf("payload = %q", got.Payload)
	}
}

// THE POINT OF THE MAC. Without it an id is a claim, not a credential, and
// multi-client home would hand any sender another client's stream.
func TestAForgedFrameIsRejected(t *testing.T) {
	t.Parallel()
	real := NewIdentity(1, []byte("client-one-key-client-one-key-32b"))
	attacker := NewIdentity(1, []byte("WRONG-key-WRONG-key-WRONG-key-32b"))

	raw := Frame{Seq: 1, Epoch: 1, Payload: []byte("mine")}.PackAs(attacker)

	if _, err := UnpackAs(raw, real); err == nil {
		t.Fatal("a frame claiming client 1 with the wrong key was ACCEPTED; " +
			"the client id would be a claim rather than a credential")
	}
}

// A single flipped bit anywhere - header or payload - must fail the check.
func TestTamperingAnywhereIsDetected(t *testing.T) {
	t.Parallel()
	id := NewIdentity(7, []byte("seven-key-seven-key-seven-key-32b"))
	orig := Frame{Seq: 500, Epoch: 9, PathID: 2, Payload: []byte("abcdefghij")}.PackAs(id)

	for i := range orig {
		raw := append([]byte(nil), orig...)
		raw[i] ^= 0x01
		if _, err := UnpackAs(raw, id); err == nil {
			// Byte 2 is the version; flipping it makes a DIFFERENT version,
			// which must also be refused, so no index may pass.
			t.Fatalf("tampering byte %d was not detected", i)
		}
	}
}

// A v2 frame must not be silently accepted by a v3 reader that has a key:
// downgrade-to-unauthenticated is the classic way an auth layer is bypassed.
func TestAV2FrameCannotDowngradeAnAuthenticatedReader(t *testing.T) {
	t.Parallel()
	id := NewIdentity(3, []byte("three-key-three-key-three-key-32b"))
	v2 := Frame{Seq: 1, Epoch: 1, Payload: []byte("plain")}.Pack()

	if _, err := UnpackAs(v2, id); err == nil {
		t.Fatal("an unauthenticated v2 frame was accepted by an authenticated " +
			"reader; that is a downgrade attack")
	}
}

// Home must be able to READ the id before it can pick a key: identities are
// per client, so the lookup has to happen on untrusted bytes first, and only
// then is the MAC checked. That peek must never be mistaken for verification.
func TestPeekClientIDReadsWithoutVerifying(t *testing.T) {
	t.Parallel()
	id := NewIdentity(0xDEADBEEF, []byte("peek-key-peek-key-peek-key-32byte"))
	raw := Frame{Seq: 1, Epoch: 1, Payload: []byte("x")}.PackAs(id)

	got, ok := PeekClientID(raw)
	if !ok || got != 0xDEADBEEF {
		t.Fatalf("PeekClientID = %#x, %v; want 0xdeadbeef, true", got, ok)
	}
	// A v2 frame has no id to peek at.
	if _, ok := PeekClientID(Frame{Seq: 1}.Pack()); ok {
		t.Error("PeekClientID claimed an id on a v2 frame")
	}
	// And peeking must NOT be usable as a verification shortcut: a forged
	// frame still peeks fine, which is exactly why the MAC check is separate.
	forged := Frame{Seq: 1}.PackAs(NewIdentity(0xDEADBEEF, []byte("nope-nope-nope-nope-nope-nope-32b")))
	if got, ok := PeekClientID(forged); !ok || got != 0xDEADBEEF {
		t.Error("peek should still read the claimed id on a forged frame")
	}
	if _, err := UnpackAs(forged, id); err == nil {
		t.Error("forged frame passed verification")
	}
}

func TestHeaderLenV3LeavesLessRoomAndSaysSo(t *testing.T) {
	t.Parallel()
	// MTU math is load-bearing on this project: pbz0 is sized as
	// (smallest leg MTU - header). A wider header means a smaller tunnel MTU,
	// and getting it wrong fragments or silently drops large packets.
	if HeaderLenV3 <= HeaderLen {
		t.Fatalf("HeaderLenV3 (%d) must exceed HeaderLen (%d)", HeaderLenV3, HeaderLen)
	}
	id := NewIdentity(1, []byte("mtu-key-mtu-key-mtu-key-mtu-key32"))
	raw := Frame{Seq: 1, Payload: []byte("1234567890")}.PackAs(id)
	if len(raw) != HeaderLenV3+10 {
		t.Fatalf("v3 frame len = %d, want %d", len(raw), HeaderLenV3+10)
	}
}

func TestV3WireFormatExactBytes(t *testing.T) {
	t.Parallel()
	id := NewIdentity(0x01020304, []byte("0123456789abcdef0123456789abcdef"))
	f := Frame{Seq: 1, Epoch: 2, PathID: 3, Flags: 0, Payload: []byte("hello")}
	want := []byte{
		0x50, 0x42, 0x03, 0x00, 0x03,
		0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x01,
		0x00, 0x00, 0x00, 0x02,
		0x01, 0x02, 0x03, 0x04,
		0xc8, 0x09, 0xe1, 0xe2, 0xf3, 0xe1, 0x00, 0xce,
		0x68, 0x65, 0x6c, 0x6c, 0x6f,
	}

	got := f.AppendAs(make([]byte, 0, 64), id)
	if !bytes.Equal(got, want) {
		t.Fatalf("wire bytes = %x, want %x", got, want)
	}
	unpacked, err := UnpackAs(want, id)
	if err != nil {
		t.Fatalf("UnpackAs: %v", err)
	}
	if unpacked.ClientID != 0x01020304 || unpacked.Seq != 1 || unpacked.Epoch != 2 || unpacked.PathID != 3 {
		t.Fatalf("unexpected header fields: %+v", unpacked)
	}
	if !bytes.Equal(unpacked.Payload, []byte("hello")) {
		t.Fatalf("payload = %q, want %q", unpacked.Payload, "hello")
	}
}

func TestZeroInitializedIdentityFallback(t *testing.T) {
	t.Parallel()
	key := []byte("0123456789abcdef0123456789abcdef")
	zeroID := &Identity{ClientID: 7, key: key}
	f := Frame{Seq: 11, Epoch: 4, PathID: 2, Payload: []byte("fallback")}

	raw := f.AppendAs(nil, zeroID)
	if len(raw) != 37 {
		t.Fatalf("len = %d, want 37", len(raw))
	}
	got, err := UnpackAs(raw, zeroID)
	if err != nil {
		t.Fatalf("UnpackAs on zero-initialized Identity: %v", err)
	}
	if !bytes.Equal(got.Payload, []byte("fallback")) {
		t.Fatalf("payload = %q, want %q", got.Payload, "fallback")
	}
}

func TestPackAsInitialCapacityUnsealedAndSealed(t *testing.T) {
	t.Parallel()
	payload := make([]byte, 100)
	f := Frame{Seq: 1, Epoch: 1, PathID: 1, Payload: payload}

	v2 := f.PackAs(nil)
	if len(v2) != 117 || cap(v2) != 117 {
		t.Fatalf("v2 PackAs len=%d cap=%d, want len=117 cap=117", len(v2), cap(v2))
	}

	plainID := NewIdentity(1, []byte("0123456789abcdef0123456789abcdef"))
	v3Plain := f.PackAs(plainID)
	if len(v3Plain) != 129 || cap(v3Plain) != 129 {
		t.Fatalf("v3 unsealed PackAs len=%d cap=%d, want len=129 cap=129", len(v3Plain), cap(v3Plain))
	}

	sealed, err := NewSealedIdentity(1, []byte("0123456789abcdef0123456789abcdef"))
	if err != nil {
		t.Fatalf("NewSealedIdentity: %v", err)
	}
	v3Sealed := f.PackAs(sealed)
	if len(v3Sealed) != 157 || cap(v3Sealed) != 157 {
		t.Fatalf("v3 sealed PackAs len=%d cap=%d, want len=157 cap=157", len(v3Sealed), cap(v3Sealed))
	}
}

func runIdentityRoundTripWorker(id *Identity, workerID, iters int, errCh chan<- error) {
	wire := make([]byte, 0, 256)
	plain := make([]byte, 0, 256)
	for i := 0; i < iters; i++ {
		msg := []byte(fmt.Sprintf("worker-%d-iter-%d", workerID, i))
		f := Frame{Seq: uint64(i), Epoch: 1, PathID: uint8(workerID), Payload: msg}
		wire = f.AppendAs(wire[:0], id)
		got, err := UnpackAsInto(wire, id, plain[:0])
		if err != nil {
			errCh <- fmt.Errorf("worker %d iter %d: %w", workerID, i, err)
			return
		}
		if !bytes.Equal(got.Payload, msg) {
			errCh <- fmt.Errorf("worker %d iter %d: got %q, want %q", workerID, i, got.Payload, msg)
			return
		}
	}
}

func TestIdentityConcurrentSignAndVerify(t *testing.T) {
	t.Parallel()
	plain := NewIdentity(42, []byte("0123456789abcdef0123456789abcdef")).
		WithPreviousKey([]byte("fedcba9876543210fedcba9876543210"))
	sealed, err := NewSealedIdentity(42, []byte("0123456789abcdef0123456789abcdef"))
	if err != nil {
		t.Fatalf("NewSealedIdentity: %v", err)
	}

	for _, id := range []*Identity{plain, sealed} {
		errCh := make(chan error, 8)
		var wg sync.WaitGroup
		for w := 0; w < 8; w++ {
			wg.Add(1)
			go func(workerID int) {
				defer wg.Done()
				runIdentityRoundTripWorker(id, workerID, 200, errCh)
			}(w)
		}
		wg.Wait()
		close(errCh)
		for err := range errCh {
			t.Fatal(err)
		}
	}
}
