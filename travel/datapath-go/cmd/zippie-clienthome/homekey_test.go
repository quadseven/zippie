package main

import (
	"crypto/ecdh"
	"crypto/ecdsa"
	"crypto/ed25519"
	"crypto/elliptic"
	"crypto/rand"
	"crypto/x509"
	"encoding/hex"
	"encoding/pem"
	"os"
	"path/filepath"
	"strings"
	"testing"
)

// Home's key pair of RFC 5903 section 8.1 (its responder), and the same key as
// `openssl pkcs8 -topk8 -nocrypt -outform DER` writes it.
const (
	testHomeScalar = "c6ef9c5d78ae012a011164acb397ce2088685d8f06bf9be0b283ab46476bee53"
	testHomePKCS8  = "3041020100301306072a8648ce3d020106082a8648ce3d030107042730250201" +
		"010420c6ef9c5d78ae012a011164acb397ce2088685d8f06bf9be0b283ab4647" +
		"6bee53"
)

func testHomePEM(t *testing.T, blockType string) string {
	t.Helper()
	der, err := hex.DecodeString(testHomePKCS8)
	if err != nil {
		t.Fatalf("bad hex in the test: %v", err)
	}
	return string(pem.EncodeToMemory(&pem.Block{Type: blockType, Bytes: der}))
}

func writeKeyFile(t *testing.T, content string) string {
	t.Helper()
	path := filepath.Join(t.TempDir(), "home-key.pem")
	if err := os.WriteFile(path, []byte(content), 0o600); err != nil {
		t.Fatalf("write key: %v", err)
	}
	return path
}

func testHomeKey(t *testing.T) *ecdh.PrivateKey {
	t.Helper()
	key, err := loadHomeKey(writeKeyFile(t, testHomePEM(t, "PRIVATE KEY")))
	if err != nil {
		t.Fatalf("loadHomeKey: %v", err)
	}
	return key
}

func TestHomeKeyIsTheOneInTheFile(t *testing.T) {
	if got := hex.EncodeToString(testHomeKey(t).Bytes()); got != testHomeScalar {
		t.Fatalf("scalar = %s, want %s", got, testHomeScalar)
	}
}

func pkcs8(t *testing.T, key any) string {
	t.Helper()
	der, err := x509.MarshalPKCS8PrivateKey(key)
	if err != nil {
		t.Fatalf("marshal: %v", err)
	}
	return string(pem.EncodeToMemory(&pem.Block{Type: "PRIVATE KEY", Bytes: der}))
}

func TestAWrongHomeKeyIsRefusedAndNotPrinted(t *testing.T) {
	p384, err := ecdsa.GenerateKey(elliptic.P384(), rand.Reader)
	if err != nil {
		t.Fatal(err)
	}
	_, signingOnly, err := ed25519.GenerateKey(rand.Reader)
	if err != nil {
		t.Fatal(err)
	}
	lines := strings.Split(strings.TrimSpace(testHomePEM(t, "PRIVATE KEY")), "\n")

	for name, path := range map[string]string{
		"no file":            filepath.Join(t.TempDir(), "absent.pem"),
		"empty":              writeKeyFile(t, ""),
		"the bare scalar":    writeKeyFile(t, testHomeScalar),
		"another PEM type":   writeKeyFile(t, testHomePEM(t, "EC PRIVATE KEY")),
		"a line missing":     writeKeyFile(t, strings.Join(append(lines[:1:1], lines[2:]...), "\n")),
		"a key on P-384":     writeKeyFile(t, pkcs8(t, p384)),
		"a signing-only key": writeKeyFile(t, pkcs8(t, signingOnly)),
	} {
		_, err := loadHomeKey(path)
		if err == nil {
			t.Errorf("%s: loaded", name)
			continue
		}
		for _, secret := range append([]string{testHomeScalar}, lines[1:len(lines)-1]...) {
			if strings.Contains(err.Error(), secret) {
				t.Errorf("%s: the error prints the key", name)
			}
		}
	}
}
