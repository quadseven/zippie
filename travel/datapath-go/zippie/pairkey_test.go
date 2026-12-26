package zippie

import (
	"bytes"
	"crypto/ecdh"
	"encoding/hex"
	"errors"
	"testing"
)

// The two key pairs of RFC 5903 section 8.1: the initiator is the phone, the
// responder is home.
const (
	rfcPhonePrivate = "C88F01F510D9AC3F70A292DAA2316DE544E9AAB8AFE84049C62A9C57862D1433"
	rfcPhonePublic  = "04" +
		"DAD0B65394221CF9B051E1FECA5787D098DFE637FC90B9EF945D0C3772581180" +
		"5271A0461CDB8252D61F1C456FA3E59AB1F45B33ACCF5F58389E0577B8990BB3"
	rfcHomePrivate = "C6EF9C5D78AE012A011164ACB397CE2088685D8F06BF9BE0B283AB46476BEE53"
	rfcHomePublic  = "04" +
		"D12DFB5289C8D4F81208B70270398C342296970A0BCCB74C736FC7554494BF63" +
		"56FBF3CA366CC23E8157854C13C58D6AAC23F046ADA30F8353E74F33039872AB"
)

func unhex(t *testing.T, s string) []byte {
	t.Helper()
	b, err := hex.DecodeString(s)
	if err != nil {
		t.Fatalf("bad hex in the test: %v", err)
	}
	return b
}

func p256Private(t *testing.T, scalar string) *ecdh.PrivateKey {
	t.Helper()
	k, err := ecdh.P256().NewPrivateKey(unhex(t, scalar))
	if err != nil {
		t.Fatalf("private key: %v", err)
	}
	return k
}

// phonePairKey is the phone's side of HomePairKey. The apps have their own.
func phonePairKey(phone *ecdh.PrivateKey, homePublic []byte, clientID uint32) ([]byte, error) {
	secret, err := agree(phone, homePublic)
	if err != nil {
		return nil, err
	}
	return derivePairKey(secret, clientID, phone.PublicKey().Bytes(), homePublic), nil
}

func TestPairKeyEqualsTheValueOpenSSLGives(t *testing.T) {
	// Source: OpenSSL 3.5.10, from the shared secret (girx) and the public keys
	// printed in RFC 5903 section 8.1, for client id 7:
	//   openssl kdf -keylen 32 -kdfopt digest:SHA256 -kdfopt hexkey:<girx> \
	//     -kdfopt hexsalt:<"zippie/pair/v1" in hex> \
	//     -kdfopt hexinfo:00000007<phone public><home public> HKDF
	want := unhex(t, "0d0923e076a2b460ffa19422920d1e5899a692e5c901d2feb8569868fc24d8e3")

	got, err := HomePairKey(p256Private(t, rfcHomePrivate), unhex(t, rfcPhonePublic), 7)
	if err != nil {
		t.Fatalf("HomePairKey: %v", err)
	}
	if !bytes.Equal(got, want) {
		t.Fatalf("home's key = %x, want %x", got, want)
	}
	got, err = phonePairKey(p256Private(t, rfcPhonePrivate), unhex(t, rfcHomePublic), 7)
	if err != nil {
		t.Fatalf("phonePairKey: %v", err)
	}
	if !bytes.Equal(got, want) {
		t.Fatalf("the phone's key = %x, want %x", got, want)
	}
}

func TestPairKeyRefusesWhatIsNotAPublicKey(t *testing.T) {
	home := p256Private(t, rfcHomePrivate)
	good := unhex(t, rfcPhonePublic)
	offCurve := append([]byte(nil), good...)
	offCurve[len(offCurve)-1] ^= 1

	for name, pub := range map[string][]byte{
		"empty":                 nil,
		"the point at infinity": {0},
		"compressed":            append([]byte{3}, good[1:33]...),
		"one byte short":        good[:64],
		"one byte long":         append(append([]byte(nil), good...), 0),
		"not on the curve":      offCurve,
	} {
		if _, err := HomePairKey(home, pub, 7); !errors.Is(err, ErrBadPublicKey) {
			t.Errorf("%s: err = %v, want ErrBadPublicKey", name, err)
		}
	}
}

func TestOnlyThePhonesOwnKeyIsAccepted(t *testing.T) {
	home := p256Private(t, rfcHomePrivate)
	homeKey, err := HomePairKey(home, unhex(t, rfcPhonePublic), 7)
	if err != nil {
		t.Fatalf("HomePairKey: %v", err)
	}
	registered, err := NewSealedIdentity(7, homeKey)
	if err != nil {
		t.Fatalf("NewSealedIdentity: %v", err)
	}
	reg := NewClientRegistry()
	reg.Add(registered)

	frameFrom := func(scalar string) []byte {
		key, err := phonePairKey(p256Private(t, scalar), unhex(t, rfcHomePublic), 7)
		if err != nil {
			t.Fatalf("phonePairKey: %v", err)
		}
		id, err := NewSealedIdentity(7, key)
		if err != nil {
			t.Fatalf("NewSealedIdentity: %v", err)
		}
		return Frame{Seq: 1, Epoch: 1, Payload: []byte("hello")}.PackAs(id)
	}

	f, _, err := reg.Verify(frameFrom(rfcPhonePrivate))
	if err != nil || string(f.Payload) != "hello" {
		t.Fatalf("the paired phone: payload %q, err %v", f.Payload, err)
	}
	// Any other private key: here 1, the smallest there is.
	other := "0000000000000000000000000000000000000000000000000000000000000001"
	if _, _, err := reg.Verify(frameFrom(other)); !errors.Is(err, ErrUnauthenticated) {
		t.Fatalf("another key under the same id: err = %v, want ErrUnauthenticated", err)
	}
}
