package zippie

import (
	"crypto/ecdh"
	"crypto/hmac"
	"crypto/sha256"
	"encoding/binary"
	"errors"
)

// The key a phone and home share, agreed rather than sent.
//
// Each end holds a P-256 private key and knows the other's public key. P-256,
// because the secure hardware of an iPhone can hold such a key and agree with it
// without giving it out. Both keys are long-lived, so whoever gets one of the
// private keys can also open frames recorded earlier.
//
// The agreed secret goes through HKDF-SHA256 (RFC 5869), written out here for
// the one block that is needed, because this module has no dependencies.

const pairKeySalt = "zippie/pair/v1"

// ErrBadPublicKey is a public key that is not an uncompressed point on P-256.
var ErrBadPublicKey = errors.New("not an uncompressed P-256 public key")

// HomePairKey is home's side: its own private key and the phone's public key.
func HomePairKey(home *ecdh.PrivateKey, phonePublic []byte, clientID uint32) ([]byte, error) {
	secret, err := agree(home, phonePublic)
	if err != nil {
		return nil, err
	}
	return derivePairKey(secret, clientID, phonePublic, home.PublicKey().Bytes()), nil
}

func agree(own *ecdh.PrivateKey, peerPublic []byte) ([]byte, error) {
	// Refuses every other encoding, the point at infinity and a point that is
	// not on the curve.
	peer, err := ecdh.P256().NewPublicKey(peerPublic)
	if err != nil {
		return nil, ErrBadPublicKey
	}
	return own.ECDH(peer)
}

func derivePairKey(secret []byte, clientID uint32, phonePublic, homePublic []byte) []byte {
	extract := hmac.New(sha256.New, []byte(pairKeySalt))
	extract.Write(secret)

	info := binary.BigEndian.AppendUint32(nil, clientID)
	info = append(info, phonePublic...)
	info = append(info, homePublic...)

	expand := hmac.New(sha256.New, extract.Sum(nil))
	expand.Write(info)
	expand.Write([]byte{1})
	return expand.Sum(nil)
}
