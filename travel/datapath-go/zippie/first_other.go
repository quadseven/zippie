//go:build !linux

package zippie

import (
	"errors"
	"net"
)

// The router and the home end run Linux.
var expedited []byte

func receiveTOS(*net.UDPConn) error { return errors.New("only on Linux") }

func tosOf([]byte) uint8 { return 0 }
