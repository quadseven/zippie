//go:build !linux

package main

import (
	"errors"
	"net/netip"
)

// Never reached: openTUN refuses non-Linux first. See ioctl_other.go.
func (t *tunDevice) up(map[uint32][]netip.Prefix) error { return errors.New("tun: linux only") }
