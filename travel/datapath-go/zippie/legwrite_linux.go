package zippie

import (
	"net"
	"sync"
	"syscall"
)

// legWriter sends on a leg's socket and never waits. net.UDPConn waits at a full send
// buffer until half of it is free, which took 0.5 s at 5 Mbit/s, and one goroutine sends
// for all legs: a call on the good leg stood still for as long (#750). Only a leg that
// carries alone waits, see sendOnLinkMode.
//
// The callback and the address are kept, so that a packet costs no allocation.
type legWriter struct {
	mu     sync.Mutex
	raw    syscall.RawConn
	try    func(fd uintptr) bool
	b, oob []byte
	to     syscall.SockaddrInet4 // every leg socket is udp4, see dial
	err    error
}

func (w *legWriter) write(conn *net.UDPConn, b, oob []byte, to *net.UDPAddr) error {
	w.mu.Lock()
	defer w.mu.Unlock()
	if w.raw == nil {
		raw, err := conn.SyscallConn()
		if err != nil {
			return err
		}
		w.raw, w.try = raw, w.once
	}
	ip := to.IP.To4()
	if ip == nil {
		return &net.AddrError{Err: "a leg needs an IPv4 address", Addr: to.String()}
	}
	copy(w.to.Addr[:], ip)
	w.to.Port, w.b, w.oob = to.Port, b, oob
	err := w.raw.Write(w.try)
	w.b, w.oob = nil, nil
	if err != nil {
		return err // closed
	}
	return w.err
}

// once reports true whatever happened: false would wait for room.
func (w *legWriter) once(fd uintptr) bool {
	for {
		if w.oob == nil {
			w.err = syscall.Sendto(int(fd), w.b, syscall.MSG_DONTWAIT, &w.to)
		} else {
			w.err = syscall.Sendmsg(int(fd), w.b, w.oob, &w.to, syscall.MSG_DONTWAIT)
		}
		if w.err != syscall.EINTR {
			return true
		}
	}
}
