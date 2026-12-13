package zippie

import (
	"bytes"
	"testing"
)

// Sealing at the FRAME level, which is where the downgrade attacks live.

func sealedID(t *testing.T, id uint32, key string) *Identity {
	t.Helper()
	i, err := NewSealedIdentity(id, []byte(key))
	if err != nil {
		t.Fatalf("NewSealedIdentity: %v", err)
	}
	return i
}

func TestASealedFrameRoundTrips(t *testing.T) {
	t.Parallel()
	id := sealedID(t, 1, "client-one-key-client-one-key-32b")
	want := []byte("an IP packet from this phone")

	raw := Frame{Seq: 7, Epoch: 3, PathID: 2, Payload: want}.PackAs(id)
	got, err := UnpackAs(raw, id)
	if err != nil {
		t.Fatalf("UnpackAs: %v", err)
	}
	if !bytes.Equal(got.Payload, want) {
		t.Errorf("payload = %q, want %q", got.Payload, want)
	}
	if got.Seq != 7 || got.Epoch != 3 || got.PathID != 2 {
		t.Errorf("header did not survive: %+v", got)
	}
	if got.Flags&FlagEncrypted == 0 {
		t.Error("the encrypted flag did not survive the round trip")
	}
}

// The whole point: what goes on the wire must not contain the packet.
func TestTheClientsPacketIsNotVisibleOnTheWire(t *testing.T) {
	t.Parallel()
	id := sealedID(t, 1, "client-one-key-client-one-key-32b")
	secret := []byte("Host: private.internal.example")

	raw := Frame{Seq: 1, Payload: secret}.PackAs(id)
	if bytes.Contains(raw, secret) {
		t.Fatal("the phone's packet is readable in the frame on the wire")
	}
}

// THE DOWNGRADE ATTACK. A reader that expects encryption must refuse a
// cleartext frame, or an attacker just clears the flag and encryption becomes
// optional in practice.
func TestACleartextFrameIsRefusedByASealedReader(t *testing.T) {
	t.Parallel()
	plain := NewIdentity(1, []byte("client-one-key-client-one-key-32b"))
	sealed := sealedID(t, 1, "client-one-key-client-one-key-32b")

	// Same client id, same key, no encryption - a valid v3 frame in every
	// other respect, which is exactly what makes it dangerous.
	raw := Frame{Seq: 1, Payload: []byte("cleartext")}.PackAs(plain)

	if _, err := UnpackAs(raw, sealed); err == nil {
		t.Fatal("a sealed reader accepted a cleartext frame; encryption is " +
			"optional for anyone who can send one")
	}
}

// The mirror: ciphertext handed to a reader with no sealer must be refused
// rather than passed upward as if it were payload.
func TestASealedFrameIsRefusedByAPlainReader(t *testing.T) {
	t.Parallel()
	plain := NewIdentity(1, []byte("client-one-key-client-one-key-32b"))
	sealed := sealedID(t, 1, "client-one-key-client-one-key-32b")

	raw := Frame{Seq: 1, Payload: []byte("secret")}.PackAs(sealed)
	if _, err := UnpackAs(raw, plain); err == nil {
		t.Fatal("a plain reader accepted ciphertext and would hand it upward " +
			"as traffic")
	}
}

// The encrypted flag is inside the AEAD's additional data, so clearing it on
// the wire must break the tag rather than change the interpretation.
func TestClearingTheEncryptedFlagBreaksTheFrame(t *testing.T) {
	t.Parallel()
	id := sealedID(t, 1, "client-one-key-client-one-key-32b")
	raw := Frame{Seq: 1, Payload: []byte("secret")}.PackAs(id)

	tampered := append([]byte(nil), raw...)
	tampered[3] &^= FlagEncrypted // clear the flag in the header

	if _, err := UnpackAs(tampered, id); err == nil {
		t.Fatal("clearing the encrypted flag produced an acceptable frame")
	}
}

// Renumbering must fail even though the attacker cannot read the payload: a
// reassembler fed forged sequence numbers drops real traffic as duplicates.
func TestRenumberingASealedFrameIsDetected(t *testing.T) {
	t.Parallel()
	id := sealedID(t, 1, "client-one-key-client-one-key-32b")
	raw := Frame{Seq: 1, Payload: []byte("secret")}.PackAs(id)

	tampered := append([]byte(nil), raw...)
	tampered[12] ^= 0xFF // low byte of the sequence number

	if _, err := UnpackAs(tampered, id); err == nil {
		t.Fatal("a renumbered sealed frame was accepted")
	}
}

func TestAnotherClientCannotOpenASealedFrame(t *testing.T) {
	t.Parallel()
	mine := sealedID(t, 1, "aaaa-key-aaaa-key-aaaa-key-aaaa32")
	// Same id, different key - the forger case.
	forger := sealedID(t, 1, "WRONG-key-WRONG-key-WRONG-key-32b")

	raw := Frame{Seq: 1, Payload: []byte("secret")}.PackAs(mine)
	if _, err := UnpackAs(raw, forger); err == nil {
		t.Fatal("a client with the wrong key opened the frame")
	}
}

// Home routes by client id before it can decrypt, so peeking must still work
// on a sealed frame.
func TestPeekStillWorksOnASealedFrame(t *testing.T) {
	t.Parallel()
	id := sealedID(t, 42, "client-one-key-client-one-key-32b")
	raw := Frame{Seq: 1, Payload: []byte("secret")}.PackAs(id)

	got, ok := PeekClientID(raw)
	if !ok || got != 42 {
		t.Fatalf("PeekClientID = (%d, %v), want (42, true)", got, ok)
	}
}

// A sealed empty payload must not be mistaken for a truncated frame.
func TestAnEmptyPayloadSealsAndOpens(t *testing.T) {
	t.Parallel()
	id := sealedID(t, 1, "client-one-key-client-one-key-32b")
	raw := Frame{Seq: 1, Payload: nil}.PackAs(id)

	got, err := UnpackAs(raw, id)
	if err != nil {
		t.Fatalf("UnpackAs: %v", err)
	}
	if len(got.Payload) != 0 {
		t.Errorf("payload = %q, want empty", got.Payload)
	}
}

func TestUnpackAsIntoReusesCallerBufferAndGuardsAliasing(t *testing.T) {
	t.Parallel()
	id := sealedID(t, 1, "client-one-key-client-one-key-32b")
	raw := Frame{Seq: 7, Epoch: 3, PathID: 2, Payload: []byte("hello sealed")}.PackAs(id)
	rawCopy := append([]byte(nil), raw...)

	dst := make([]byte, 0, 128)
	got, err := UnpackAsInto(raw, id, dst)
	if err != nil {
		t.Fatalf("UnpackAsInto: %v", err)
	}
	if !bytes.Equal(got.Payload, []byte("hello sealed")) {
		t.Fatalf("payload = %q, want %q", got.Payload, "hello sealed")
	}
	if &got.Payload[0] != &dst[:1][0] {
		t.Fatal("UnpackAsInto did not reuse disjoint caller buffer")
	}

	// Passing an overlapping buffer (raw[:0]) must fall back without mutating raw.
	aliased, err := UnpackAsInto(raw, id, raw[:0])
	if err != nil {
		t.Fatalf("UnpackAsInto with overlapping dst: %v", err)
	}
	if !bytes.Equal(aliased.Payload, []byte("hello sealed")) {
		t.Fatalf("aliased payload = %q, want %q", aliased.Payload, "hello sealed")
	}
	if !bytes.Equal(raw, rawCopy) {
		t.Fatal("UnpackAsInto mutated raw when dst overlapped raw")
	}
}

func TestUnpackAuthIntoReusesCallerBuffer(t *testing.T) {
	t.Parallel()
	id := sealedID(t, 1, "client-one-key-client-one-key-32b")
	raw := Frame{Seq: 9, Epoch: 4, PathID: 1, Payload: []byte("auth payload")}.PackAs(id)

	dst := make([]byte, 0, 128)
	got, authed, err := UnpackAuthInto(raw, id, AuthRequire, dst)
	if err != nil || !authed {
		t.Fatalf("UnpackAuthInto = (%+v, %v, %v), want authed=true err=nil", got, authed, err)
	}
	if !bytes.Equal(got.Payload, []byte("auth payload")) {
		t.Fatalf("payload = %q, want %q", got.Payload, "auth payload")
	}
	if &got.Payload[0] != &dst[:1][0] {
		t.Fatal("UnpackAuthInto did not reuse caller buffer")
	}
}

func TestSchedulerBuildAsDuplicateDistinctPathAAD(t *testing.T) {
	t.Parallel()
	id := sealedID(t, 5, "client-one-key-client-one-key-32b")
	s := NewScheduler()
	s.AddPath(PathState{PathID: 1, Name: "wan0", Weight: 100, Healthy: true})
	s.AddPath(PathState{PathID: 2, Name: "wan1", Weight: 100, Healthy: true})

	payload := bytes.Repeat([]byte{0x42}, 100)
	dst := make([]byte, 0, 512)
	ids, frames, dst := s.BuildAs(payload, ModeDuplicate, 9, id, dst[:0])
	if len(ids) != 2 || len(frames) != 2 {
		t.Fatalf("BuildAs returned %d ids and %d frames, want 2 and 2", len(ids), len(frames))
	}
	for i, wantPath := range []uint8{1, 2} {
		if len(frames[i]) != 157 {
			t.Fatalf("frame[%d] len = %d, want 157", i, len(frames[i]))
		}
		got, err := UnpackAs(frames[i], id)
		if err != nil {
			t.Fatalf("UnpackAs frame[%d]: %v", i, err)
		}
		if got.PathID != wantPath || !bytes.Equal(got.Payload, payload) {
			t.Fatalf("frame[%d] PathID=%d, want %d", i, got.PathID, wantPath)
		}
	}
	// Mutating PathID breaks AAD/MAC authentication.
	tampered := append([]byte(nil), frames[0]...)
	tampered[4] = 2
	if _, err := UnpackAs(tampered, id); err == nil {
		t.Fatal("mutated PathID was accepted on duplicate sealed frame")
	}
}

func BenchmarkSealedAppendAs(b *testing.B) {
	id, _ := NewSealedIdentity(1, bytes.Repeat([]byte{0x5A}, 32))
	f := Frame{Seq: 1, Epoch: 1, PathID: 1, Payload: bytes.Repeat([]byte{0x5A}, 1400)}
	dst := make([]byte, 0, 2048)
	b.SetBytes(1457)
	b.ResetTimer()
	for i := 0; i < b.N; i++ {
		dst = f.AppendAs(dst[:0], id)
	}
}

func BenchmarkSealedUnpackAsInto(b *testing.B) {
	id, _ := NewSealedIdentity(1, bytes.Repeat([]byte{0x5A}, 32))
	raw := Frame{Seq: 1, Epoch: 1, PathID: 1, Payload: bytes.Repeat([]byte{0x5A}, 1400)}.PackAs(id)
	plain := make([]byte, 0, 2048)
	b.SetBytes(1457)
	b.ResetTimer()
	for i := 0; i < b.N; i++ {
		if _, err := UnpackAsInto(raw, id, plain[:0]); err != nil {
			b.Fatal(err)
		}
	}
}

func BenchmarkSealedPackAs(b *testing.B) {
	id, _ := NewSealedIdentity(1, bytes.Repeat([]byte{0x5A}, 32))
	f := Frame{Seq: 1, Epoch: 1, PathID: 1, Payload: bytes.Repeat([]byte{0x5A}, 1400)}
	b.SetBytes(1457)
	b.ResetTimer()
	for i := 0; i < b.N; i++ {
		_ = f.PackAs(id)
	}
}

func BenchmarkSealedRoundTrip(b *testing.B) {
	id, _ := NewSealedIdentity(1, bytes.Repeat([]byte{0x5A}, 32))
	f := Frame{Seq: 1, Epoch: 1, PathID: 1, Payload: bytes.Repeat([]byte{0x5A}, 1400)}
	wire := make([]byte, 0, 2048)
	plain := make([]byte, 0, 2048)
	b.SetBytes(1457)
	b.ResetTimer()
	for i := 0; i < b.N; i++ {
		wire = f.AppendAs(wire[:0], id)
		if _, err := UnpackAsInto(wire, id, plain[:0]); err != nil {
			b.Fatal(err)
		}
	}
}

func BenchmarkBuildAsDuplicate2PathSealed(b *testing.B) {
	id, _ := NewSealedIdentity(1, bytes.Repeat([]byte{0x5A}, 32))
	s := NewScheduler()
	s.AddPath(PathState{PathID: 1, Name: "wan0", Weight: 100, Healthy: true})
	s.AddPath(PathState{PathID: 2, Name: "wan1", Weight: 100, Healthy: true})
	payload := bytes.Repeat([]byte{0x5A}, 1400)
	dst := make([]byte, 0, 4096)
	b.SetBytes(2914)
	b.ResetTimer()
	for i := 0; i < b.N; i++ {
		_, _, dst = s.BuildAs(payload, ModeDuplicate, 1, id, dst[:0])
	}
}
