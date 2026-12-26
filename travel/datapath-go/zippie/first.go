package zippie

import (
	"net"
	"net/netip"
	"time"
)

// Packets of a few named devices go first. WireGuard hides who sent a
// packet and clears its DSCP, but copies the two ECN bits of the inner packet to
// the outside. So the firewall marks the devices' packets ECT(1), after it has
// taken that mark off everybody else's, and the engine reads it here.
const (
	ecnMask = 0x03
	ect1    = 0x01
)

// firstLane bounds what may go first. A device that sends more than the rate is
// treated like any other until it is clearly under the rate again. Letting part of
// one stream go first would only put that stream out of order.
type firstLane struct {
	perSec, burst, level float64
	open                 bool
	last                 time.Time
	now                  func() time.Time
}

func newFirstLane(kbps int, now func() time.Time) *firstLane {
	perSec := float64(kbps) * 1000 / 8
	burst := perSec / 2
	return &firstLane{perSec: perSec, burst: burst, level: burst, open: true, last: now(), now: now}
}

func (l *firstLane) admit(n int) bool {
	now := l.now()
	l.level = min(l.burst, l.level+now.Sub(l.last).Seconds()*l.perSec)
	l.last = now
	// Below zero too, so that the rate counts while the lane is shut.
	l.level = max(-l.burst, l.level-float64(n))
	if l.level < 0 {
		l.open = false
	} else if l.level >= l.burst/2 {
		l.open = true
	}
	return l.open
}

// readWireGuard reads one datagram, and whether it goes first.
func (t *Transport) readWireGuard(buf, oob []byte) (n int, first bool, from netip.AddrPort, err error) {
	if t.first == nil {
		n, from, err = t.local.ReadFromUDPAddrPort(buf)
		return n, false, from, err
	}
	n, oobn, _, from, err := t.local.ReadMsgUDPAddrPort(buf, oob)
	if err == nil && tosOf(oob[:oobn])&ecnMask == ect1 {
		first = t.first.admit(n)
	}
	return n, first, from, err
}

func goesFirst(wire []byte) bool {
	return len(wire) >= HeaderLen && wire[3]&(FlagFirst|FlagKeepalive|FlagNack) == FlagFirst
}

// writeFirst sends with the class of voice, so that the packet also passes the
// others in the queue of a Wi-Fi leg.
func writeFirst(conn *net.UDPConn, b []byte, addr *net.UDPAddr) (int, error) {
	n, _, err := conn.WriteMsgUDP(b, expedited, addr)
	return n, err
}
