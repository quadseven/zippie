package main

import (
	"crypto/ecdh"
	"crypto/ecdsa"
	"crypto/x509"
	"encoding/pem"
	"errors"
	"os"
)

// loadHomeKey reads home's own private key, as this command writes it:
//
//	openssl genpkey -algorithm EC -pkeyopt ec_paramgen_curve:P-256
//
// No error carries what the file holds.
func loadHomeKey(path string) (*ecdh.PrivateKey, error) {
	raw, err := os.ReadFile(path)
	if err != nil {
		return nil, err
	}
	block, _ := pem.Decode(raw)
	if block == nil || block.Type != "PRIVATE KEY" {
		return nil, errors.New("the file holds no PKCS8 PEM private key")
	}
	parsed, err := x509.ParsePKCS8PrivateKey(block.Bytes)
	if err != nil {
		return nil, errors.New("the private key does not parse as PKCS8")
	}
	signing, ok := parsed.(*ecdsa.PrivateKey)
	if !ok {
		return nil, errors.New("the private key is not an elliptic curve key")
	}
	key, err := signing.ECDH()
	if err != nil || key.Curve() != ecdh.P256() {
		return nil, errors.New("the private key is not on P-256")
	}
	return key, nil
}
