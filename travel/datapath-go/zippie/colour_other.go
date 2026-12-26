//go:build !linux || 386

package zippie

import (
	"errors"
	"net"
)

var errNoJoin = errors.New("two engines on one port need Linux")

func joinUDP(*net.UDPAddr, string, []filterOp) (*net.UDPConn, error) { return nil, errNoJoin }

var attachFilterFn = func(*net.UDPConn, []filterOp) error { return errNoJoin }
