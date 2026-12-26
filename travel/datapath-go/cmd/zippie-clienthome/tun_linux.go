//go:build linux

package main

import (
	"fmt"
	"net"
	"net/netip"
	"syscall"
	"unsafe"
)

// ifreqFlags is struct ifreq as SIOCGIFFLAGS and SIOCSIFFLAGS use it.
type ifreqFlags struct {
	name  [syscall.IFNAMSIZ]byte
	flags uint16
	_     [22]byte
}

// rtentry is struct rtentry of linux/route.h on a 64-bit machine.
type rtentry struct {
	_       uint64
	dst     syscall.RawSockaddrInet4
	gateway syscall.RawSockaddrInet4
	genmask syscall.RawSockaddrInet4
	flags   uint16
	_       int16
	_       uint64
	_       uintptr
	metric  int16
	dev     *byte
	mtu     uint64
	window  uint64
	irtt    uint16
}

// up brings the device up and routes the phones' addresses into it. Both go
// away with the device when the program ends. The apps give a phone an IPv4
// address only, so an IPv6 prefix gets no route.
func (t *tunDevice) up(allowed map[uint32][]netip.Prefix) error {
	fd, err := syscall.Socket(syscall.AF_INET, syscall.SOCK_DGRAM|syscall.SOCK_CLOEXEC, 0)
	if err != nil {
		return fmt.Errorf("socket: %w", err)
	}
	defer syscall.Close(fd)

	var req ifreqFlags
	copy(req.name[:len(req.name)-1], t.name)
	if err := ioctl(uintptr(fd), syscall.SIOCGIFFLAGS, uintptr(unsafe.Pointer(&req))); err != nil {
		return fmt.Errorf("read flags: %w", err)
	}
	req.flags |= syscall.IFF_UP
	if err := ioctl(uintptr(fd), syscall.SIOCSIFFLAGS, uintptr(unsafe.Pointer(&req))); err != nil {
		return fmt.Errorf("bring up: %w", err)
	}

	for _, prefixes := range allowed {
		for _, p := range prefixes {
			if !p.Addr().Is4() {
				continue
			}
			rt := rtentry{
				dst:     syscall.RawSockaddrInet4{Family: syscall.AF_INET, Addr: p.Addr().As4()},
				genmask: syscall.RawSockaddrInet4{Family: syscall.AF_INET, Addr: [4]byte(net.CIDRMask(p.Bits(), 32))},
				flags:   syscall.RTF_UP,
				dev:     &req.name[0],
			}
			if err := ioctl(uintptr(fd), syscall.SIOCADDRT, uintptr(unsafe.Pointer(&rt))); err != nil {
				return fmt.Errorf("route %s: %w", p, err)
			}
		}
	}
	return nil
}
