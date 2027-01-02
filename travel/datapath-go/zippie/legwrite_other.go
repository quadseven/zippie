//go:build !linux

package zippie

import "net"

// The router and the home end run Linux. Elsewhere a write waits for room.
type legWriter struct{}

func (*legWriter) write(conn *net.UDPConn, b, oob []byte, to *net.UDPAddr) error {
	_, _, err := conn.WriteMsgUDP(b, oob, to)
	return err
}
