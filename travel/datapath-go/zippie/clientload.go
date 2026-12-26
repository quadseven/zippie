package zippie

import (
	"encoding/binary"
	"time"
)

// WireGuard's message types and the exact sizes of its control messages.
const (
	wgInitiation = 1
	wgResponse   = 2
	wgCookie     = 3
	wgData       = 4

	wgDataOverhead = 32
)

// clientBytes estimates the client bytes in a WireGuard datagram, and reports
// false for the tunnel's own overhead: handshakes and empty keepalives.
//
// An unknown shape counts as client traffic. That keeps a future protocol
// change from putting a busy bond to sleep, and it is what makes this safe on a
// phone, whose payloads are plain IP packets.
func clientBytes(p []byte) (int, bool) {
	if len(p) < 4 {
		return len(p), true
	}
	switch kind := binary.LittleEndian.Uint32(p); {
	case kind == wgInitiation && len(p) == 148,
		kind == wgResponse && len(p) == 92,
		kind == wgCookie && len(p) == 64,
		kind == wgData && len(p) == wgDataOverhead:
		return 0, false
	case kind == wgData && len(p) > wgDataOverhead:
		return len(p) - wgDataOverhead, true
	}
	return len(p), true
}

// clientIdle is how long since client traffic moved in either direction.
func (t *Transport) clientIdle(now time.Time) time.Duration {
	return max(0, now.Sub(time.Unix(0, t.lastClientNano.Load())))
}
