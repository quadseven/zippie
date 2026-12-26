//go:build linux

package zippie

import (
	"errors"
	"log"
	"net"
	"syscall"
)

// SizeSocketBuffers asks for the buffers above on conn, and logs what the
// kernel really gave.
func SizeSocketBuffers(conn *net.UDPConn, name string) {
	raw, err := conn.SyscallConn()
	if err == nil {
		err = raw.Control(func(fd uintptr) {
			sizeBuffers(int(fd), name, syscall.SetsockoptInt, syscall.GetsockoptInt)
		})
	}
	if err != nil {
		log.Printf("socket buffers on %s: not set: %v", name, err)
	}
}

// sizeBuffers takes the two system calls so a test can stand in for a kernel
// that does, or does not, let this process pass its limit.
//
// The forced option passes that limit and needs CAP_NET_ADMIN, which the
// router's agent has. Without it the plain option gives as much as the limit
// allows.
func sizeBuffers(
	fd int, name string,
	set func(fd, level, opt, value int) error,
	get func(fd, level, opt int) (int, error),
) {
	size := func(forced, plain, asked int) (int, error) {
		err := set(fd, syscall.SOL_SOCKET, forced, asked)
		if errors.Is(err, syscall.EPERM) {
			err = set(fd, syscall.SOL_SOCKET, plain, asked)
		}
		if err != nil {
			return 0, err
		}
		return get(fd, syscall.SOL_SOCKET, plain)
	}
	rcv, rerr := size(syscall.SO_RCVBUFFORCE, syscall.SO_RCVBUF, ReceiveBufferBytes)
	snd, serr := size(syscall.SO_SNDBUFFORCE, syscall.SO_SNDBUF, SendBufferBytes)
	if err := errors.Join(rerr, serr); err != nil {
		log.Printf("socket buffers on %s: not set: %v", name, err)
		return
	}
	note := ""
	// The kernel doubles what it is given, to pay for its own bookkeeping.
	if rcv < 2*ReceiveBufferBytes || snd < 2*SendBufferBytes {
		note = ", smaller than asked: raise net.core.rmem_max and wmem_max"
	}
	log.Printf("socket buffers on %s: receive %d, send %d bytes%s", name, rcv, snd, note)
}
