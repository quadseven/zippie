//go:build linux

package zippie

import (
	"bytes"
	"log"
	"net"
	"os"
	"strconv"
	"strings"
	"syscall"
	"testing"
)

func kernelLimit(t *testing.T, name string) int {
	t.Helper()
	raw, err := os.ReadFile("/proc/sys/net/core/" + name)
	if err != nil {
		t.Fatal(err)
	}
	n, err := strconv.Atoi(strings.TrimSpace(string(raw)))
	if err != nil {
		t.Fatal(err)
	}
	return n
}

func bufferSizes(t *testing.T, conn *net.UDPConn) (rcv, snd int) {
	t.Helper()
	raw, err := conn.SyscallConn()
	if err != nil {
		t.Fatal(err)
	}
	var rerr, serr error
	if err := raw.Control(func(fd uintptr) {
		rcv, rerr = syscall.GetsockoptInt(int(fd), syscall.SOL_SOCKET, syscall.SO_RCVBUF)
		snd, serr = syscall.GetsockoptInt(int(fd), syscall.SOL_SOCKET, syscall.SO_SNDBUF)
	}); err != nil || rerr != nil || serr != nil {
		t.Fatal(err, rerr, serr)
	}
	return rcv, snd
}

// Both kinds of socket a Transport owns: the WireGuard side and a leg.
func TestSocketsGetTheSizeAskedForOrTheKernelLimit(t *testing.T) {
	loop := &net.UDPAddr{IP: net.IPv4(127, 0, 0, 1)}
	tr, err := New(Config{LocalBind: loop})
	if err != nil {
		t.Fatal(err)
	}
	defer tr.Close()
	if err := tr.AddLink(LinkEndpoint{PathID: 1, Name: "leg", Weight: 1, Remote: loop}); err != nil {
		t.Fatal(err)
	}
	// socket(7): the kernel doubles the value it is given, and getsockopt
	// returns the doubled one. Without CAP_NET_ADMIN it first cuts it to the
	// limit.
	check := func(what string, got, asked, limit int) {
		if got != 2*asked && got != 2*min(asked, limit) {
			t.Errorf("%s: got %d, asked for %d with a kernel limit of %d", what, got, asked, limit)
		}
	}
	for name, conn := range map[string]*net.UDPConn{"wireguard side": tr.local, "leg": tr.links[1].conn} {
		rcv, snd := bufferSizes(t, conn)
		check(name+" receive", rcv, ReceiveBufferBytes, kernelLimit(t, "rmem_max"))
		check(name+" send", snd, SendBufferBytes, kernelLimit(t, "wmem_max"))
	}
}

func TestSocketSizeForcedPastTheKernelLimitOrReported(t *testing.T) {
	for _, mayForce := range []bool{true, false} {
		// A kernel with a limit of 212992 bytes.
		size := map[int]int{}
		set := func(_, _, opt, value int) error {
			forced := map[int]int{
				syscall.SO_RCVBUFFORCE: syscall.SO_RCVBUF,
				syscall.SO_SNDBUFFORCE: syscall.SO_SNDBUF,
			}
			if plain, ok := forced[opt]; ok {
				if !mayForce {
					return syscall.EPERM
				}
				size[plain] = 2 * value
				return nil
			}
			size[opt] = 2 * min(value, 212992)
			return nil
		}
		get := func(_, _, opt int) (int, error) { return size[opt], nil }
		var out bytes.Buffer
		log.SetOutput(&out)
		sizeBuffers(0, "eth9", set, get)
		log.SetOutput(os.Stderr)
		want := 2 * ReceiveBufferBytes
		if !mayForce {
			want = 2 * 212992
		}
		if size[syscall.SO_RCVBUF] != want {
			t.Errorf("may force %v: receive buffer %d, want %d", mayForce, size[syscall.SO_RCVBUF], want)
		}
		line := out.String()
		if !strings.Contains(line, "eth9") || !strings.Contains(line, strconv.Itoa(want)) {
			t.Errorf("may force %v: the log does not give the real size: %q", mayForce, line)
		}
		if strings.Contains(line, "smaller than asked") == mayForce {
			t.Errorf("may force %v: wrong log line: %q", mayForce, line)
		}
	}
}
