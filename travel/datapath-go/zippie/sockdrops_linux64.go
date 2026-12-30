//go:build linux && (amd64 || arm64)

package zippie

import (
	"net"
	"syscall"
	"unsafe"
)

// soMeminfo and the nine counters behind it are in asm-generic/socket.h and
// linux/sock_diag.h. The last is the datagrams dropped for a full buffer.
const soMeminfo = 55

// receiveDrops is how many datagrams the kernel dropped because conn was full.
// A socket that is already closed answers 0.
func receiveDrops(conn *net.UDPConn) uint64 {
	raw, err := conn.SyscallConn()
	if err != nil {
		return 0
	}
	var info [9]uint32
	size := uint32(unsafe.Sizeof(info))
	// The answer is the count or, for a closed socket, the zeros already there.
	_ = raw.Control(func(fd uintptr) {
		syscall.Syscall6(syscall.SYS_GETSOCKOPT, fd, syscall.SOL_SOCKET, soMeminfo,
			uintptr(unsafe.Pointer(&info)), uintptr(unsafe.Pointer(&size)), 0)
	})
	return uint64(info[8])
}
