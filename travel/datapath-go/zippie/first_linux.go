//go:build linux

package zippie

import (
	"net"
	"syscall"
	"unsafe"
)

const tosExpedited = 0xb8 // DSCP EF

// expedited is the control message that sends one datagram with that class.
var expedited = func() []byte {
	b := make([]byte, syscall.CmsgSpace(4))
	h := (*syscall.Cmsghdr)(unsafe.Pointer(&b[0]))
	h.Level, h.Type = syscall.IPPROTO_IP, syscall.IP_TOS
	h.SetLen(syscall.CmsgLen(4))
	*(*int32)(unsafe.Pointer(&b[syscall.CmsgLen(0)])) = tosExpedited
	return b
}()

// receiveTOS has conn report the TOS byte of every datagram.
func receiveTOS(conn *net.UDPConn) error {
	raw, err := conn.SyscallConn()
	if err != nil {
		return err
	}
	var serr error
	if err := raw.Control(func(fd uintptr) {
		serr = syscall.SetsockoptInt(int(fd), syscall.IPPROTO_IP, syscall.IP_RECVTOS, 1)
	}); err != nil {
		return err
	}
	return serr
}

// tosOf reads the only control message such a socket gets.
func tosOf(oob []byte) uint8 {
	if len(oob) <= syscall.CmsgLen(0) {
		return 0
	}
	h := (*syscall.Cmsghdr)(unsafe.Pointer(&oob[0]))
	if h.Level != syscall.IPPROTO_IP || h.Type != syscall.IP_TOS {
		return 0
	}
	return oob[syscall.CmsgLen(0)]
}
