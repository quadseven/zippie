package zippie

import (
	"net"
	"testing"
	"time"
)

// timeOneProbe sends one probe on leg 1 and answers it, then sends a second
// probe nobody answers. The path has a round trip time and a probe outstanding
// when it returns.
func timeOneProbe(t *testing.T, tr *Transport, far *net.UDPConn) {
	t.Helper()
	tr.SendKeepalives()
	probe, _, from := readFrame(t, far)
	reply := Frame{Seq: probe.Seq, PathID: 1, Epoch: 9, Flags: FlagKeepalive | FlagKeepaliveReply}.Pack()
	if _, err := far.WriteToUDP(reply, from); err != nil {
		t.Fatal(err)
	}
	waitFor(t, "the probe's answer timed", func() bool { return legReport(t, tr, "1").RTTMs != nil })
	tr.SendKeepalives()
}

// roundTripsKept reports what the transport still keeps for a path id: this
// end's last and smoothed readings, a probe sent and not yet answered, and the
// reading the far end reported.
func roundTripsKept(tr *Transport, id uint8) (last, smooth, outstanding, peer bool) {
	tr.linkMu.RLock()
	defer tr.linkMu.RUnlock()
	_, last = tr.linkRTT[id]
	_, smooth = tr.smoothRTT[id]
	outstanding = len(tr.kaSent[id]) > 0
	_, peer = tr.peerRTT[id]
	return last, smooth, outstanding, peer
}

// A leg replaced by a new socket on its path id has measured nothing. The
// round trip times of the leg before it are not its own, and a nil field in a
// LegReport is "not known", never zero.
func TestAReplacedLegHasNoRoundTripTime(t *testing.T) {
	t.Parallel()
	tr, _, far := tappedLeg(t, 100)
	timeOneProbe(t, tr, far)
	tr.linkMu.Lock()
	tr.peerRTT[1] = peerReading{rtt: 5 * time.Millisecond, at: time.Now()}
	tr.linkMu.Unlock()
	if last, smooth, outstanding, peer := roundTripsKept(tr, 1); !last || !smooth || !outstanding || !peer {
		t.Fatalf("before the replace: last=%v smooth=%v outstanding=%v peer=%v, want every one kept",
			last, smooth, outstanding, peer)
	}

	ep := LinkEndpoint{PathID: 1, Name: "wan", Remote: far.LocalAddr().(*net.UDPAddr), Weight: 100}
	if err := tr.AddLink(ep); err != nil {
		t.Fatal(err)
	}
	if leg := legReport(t, tr, "1"); leg.RTTMs != nil {
		t.Fatalf("a replaced leg reports rtt_ms %v, want none", *leg.RTTMs)
	}
	if last, smooth, outstanding, peer := roundTripsKept(tr, 1); last || smooth || outstanding || peer {
		t.Fatalf("a replaced leg keeps last=%v smooth=%v outstanding=%v peer=%v, want none",
			last, smooth, outstanding, peer)
	}
}

// The path id now belongs to another leg (#163), so what was measured on it
// goes with the leg it was measured on, whether its socket is still attached
// or was removed first.
func TestAForgottenLegHasNoRoundTripTime(t *testing.T) {
	t.Parallel()
	for _, tc := range []struct {
		name        string
		removeFirst bool
	}{
		{"still attached", false},
		{"removed first", true},
	} {
		t.Run(tc.name, func(t *testing.T) {
			tr, _, far := tappedLeg(t, 100)
			timeOneProbe(t, tr, far)
			tr.linkMu.Lock()
			tr.peerRTT[1] = peerReading{rtt: 5 * time.Millisecond, at: time.Now()}
			tr.linkMu.Unlock()
			if tc.removeFirst {
				tr.RemoveLink(1)
			}
			tr.ForgetLink(1)
			if last, smooth, outstanding, peer := roundTripsKept(tr, 1); last || smooth || outstanding || peer {
				t.Fatalf("a forgotten leg keeps last=%v smooth=%v outstanding=%v peer=%v, want none",
					last, smooth, outstanding, peer)
			}
		})
	}
}
