//go:build linux

package zippie

import (
	"log"
	"net"
	"runtime"
	"strings"
	"syscall"
)

// soReusePort is SO_REUSEPORT, which the syscall package does not export for every
// architecture. asm-generic/socket.h says 15, and MIPS, which some travel routers
// are built on, has its own number.
func soReusePort() int {
	if strings.HasPrefix(runtime.GOARCH, "mips") {
		return 0x200
	}
	return 15
}

// sharePort lets a successor of this process open the same UDP port, so that a new
// version can start beside the one in service (#802).
//
// AFTER THE BIND, NEVER BEFORE. Set before it, the option would also let this
// process in beside another one, and a second engine started by mistake would take
// packets away unseen. This way such a start still fails with "address already in
// use", and only a process that asks to join can.
//
// A socket that cannot be shared still carries the bond, so a failure is only logged.
func sharePort(conn *net.UDPConn, name string) {
	raw, err := conn.SyscallConn()
	if err == nil {
		var serr error
		err = raw.Control(func(fd uintptr) {
			serr = syscall.SetsockoptInt(int(fd), syscall.SOL_SOCKET, soReusePort(), 1)
		})
		if err == nil {
			err = serr
		}
	}
	if err != nil {
		log.Printf("the port of %s cannot be shared with a successor: %v", name, err)
	}
}
