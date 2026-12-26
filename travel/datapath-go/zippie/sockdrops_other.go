//go:build !(linux && (amd64 || arm64))

package zippie

import "net"

// receiveDrops is always 0 here: only Linux keeps the count, and the travel
// router and the home end are both 64-bit Linux.
func receiveDrops(*net.UDPConn) uint64 { return 0 }
