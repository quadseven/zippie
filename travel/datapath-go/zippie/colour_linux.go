//go:build linux && !386

package zippie

import (
	"fmt"
	"net"
	"os"
	"runtime"
	"syscall"
	"unsafe"
)

// soAttachReusePortCBPF is SO_ATTACH_REUSEPORT_CBPF, asm-generic/socket.h.
const soAttachReusePortCBPF = 51

// joinUDP opens a port another process already holds, and puts the filter on the group
// at once.
//
// By hand and not through net.ListenConfig, because between the bind and the filter the
// kernel spreads packets over both processes by their source. These calls follow each
// other within microseconds.
func joinUDP(addr *net.UDPAddr, device string, filter []filterOp) (*net.UDPConn, error) {
	fd, err := syscall.Socket(syscall.AF_INET, syscall.SOCK_DGRAM|syscall.SOCK_CLOEXEC, 0)
	if err != nil {
		return nil, os.NewSyscallError("socket", err)
	}
	// The connection made below holds a copy of its own.
	file := os.NewFile(uintptr(fd), "joined port")
	defer file.Close()
	if err := syscall.SetsockoptInt(fd, syscall.SOL_SOCKET, soReusePort(), 1); err != nil {
		return nil, os.NewSyscallError("share the port", err)
	}
	if device != "" {
		if err := syscall.BindToDevice(fd, device); err != nil {
			return nil, os.NewSyscallError("bind to "+device, err)
		}
	}
	sa := &syscall.SockaddrInet4{Port: addr.Port}
	copy(sa.Addr[:], addr.IP.To4())
	if err := syscall.Bind(fd, sa); err != nil {
		return nil, os.NewSyscallError("bind", err)
	}
	if err := attachFilterFdFn(fd, filter); err != nil {
		return nil, fmt.Errorf("this kernel cannot split a port: %w", err)
	}
	conn, err := net.FilePacketConn(file)
	if err != nil {
		return nil, err
	}
	return conn.(*net.UDPConn), nil
}

// attachFilterFdFn is replaced by the test of a kernel that has no such filter.
var attachFilterFdFn = attachFilterFd

func attachFilterFd(fd int, ops []filterOp) error {
	raw := make([]syscall.SockFilter, len(ops))
	for i, op := range ops {
		raw[i] = syscall.SockFilter{Code: op.code, Jt: op.jt, Jf: op.jf, K: op.k}
	}
	program := syscall.SockFprog{Len: uint16(len(raw)), Filter: &raw[0]}
	_, _, errno := syscall.Syscall6(syscall.SYS_SETSOCKOPT, uintptr(fd), syscall.SOL_SOCKET,
		soAttachReusePortCBPF, uintptr(unsafe.Pointer(&program)), unsafe.Sizeof(program), 0)
	runtime.KeepAlive(raw)
	if errno != 0 {
		return os.NewSyscallError("attach the filter", errno)
	}
	return nil
}

// attachFilterFn replaces the filter of the group conn belongs to.
var attachFilterFn = func(conn *net.UDPConn, ops []filterOp) error {
	raw, err := conn.SyscallConn()
	if err != nil {
		return err
	}
	var ferr error
	if err := raw.Control(func(fd uintptr) { ferr = attachFilterFdFn(int(fd), ops) }); err != nil {
		return err
	}
	return ferr
}
