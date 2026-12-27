package zippie

import (
	"bytes"
	"net"
	"testing"
	"time"
)

// Home cannot see the router's choice of legs. Without word of it, home went on
// sending 11 to 20% of its traffic down a leg the router had shed (#647).

func twoLegs(t *testing.T, cfg Config) *Transport {
	t.Helper()
	cfg.LocalBind = &net.UDPAddr{IP: net.IPv4(127, 0, 0, 1)}
	cfg.Classifier = DefaultClassifierConfig()
	cfg.Epoch = 7
	tr, err := New(cfg)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(tr.Close)
	for id := uint8(1); id <= 2; id++ {
		if err := tr.AddLink(LinkEndpoint{PathID: id, Name: "leg", Remote: mustSink(t), Weight: 100}); err != nil {
			t.Fatal(err)
		}
		tr.linkRTT[id] = 30 * time.Millisecond
		tr.linkRX[id] = time.Now()
	}
	return tr
}

func shed(tr *Transport, id uint8) {
	tr.linkMu.Lock()
	tr.setWeightLocked(id, 0)
	tr.linkMu.Unlock()
}

func probePayload(tr *Transport, id uint8) []byte {
	tr.linkMu.Lock()
	defer tr.linkMu.Unlock()
	return tr.probePayloadLocked(id)
}

func TestAShedLegSaysSoOnItsProbe(t *testing.T) {
	t.Parallel()
	tr := twoLegs(t, Config{})
	rtt := []byte{0, 30}
	shed(tr, 2)
	if got := probePayload(tr, 1); !bytes.Equal(got, rtt) {
		t.Errorf("the carrying leg says % x, want its round trip", got)
	}
	if got := probePayload(tr, 2); !bytes.Equal(got, probeOnly) {
		t.Errorf("the shed leg says % x, want % x", got, probeOnly)
	}

	// The last leg left carries, whatever its weight.
	tr.SetLinkHealth(1, false)
	if got := probePayload(tr, 2); !bytes.Equal(got, rtt) {
		t.Errorf("the last leg says % x, want its round trip", got)
	}
	// With none left there is nothing to tell apart.
	tr.SetLinkHealth(2, false)
	for id := uint8(1); id <= 2; id++ {
		if got := probePayload(tr, id); !bytes.Equal(got, rtt) {
			t.Errorf("with no leg up, leg %d says % x, want its round trip", id, got)
		}
	}
}

// The watch for silent legs probes on its own. A bare probe reads as a leg in use.
func TestAnExtraProbeOnAShedLegSaysSoToo(t *testing.T) {
	t.Parallel()
	tr, l, far := tappedLeg(t, 100)
	if err := tr.AddLink(LinkEndpoint{PathID: 2, Name: "other", Remote: mustSink(t), Weight: 100}); err != nil {
		t.Fatal(err)
	}
	shed(tr, 1)
	tr.sendUncounted(l, nil)
	if f, _, _ := readFrame(t, far); !bytes.Equal(f.Payload, probeOnly) {
		t.Fatalf("the extra probe says % x, want % x", f.Payload, probeOnly)
	}
}

func TestAShedLegDoesNotWidenRecovery(t *testing.T) {
	t.Parallel()
	deadline := func(isShed bool) time.Duration {
		tr := twoLegs(t, Config{ReorderDeadline: 250 * time.Millisecond, AdaptiveRecovery: true})
		tr.linkRTT[2] = 410 * time.Millisecond
		tr.notePeerRTT(Frame{PathID: 1, Flags: FlagKeepalive, Payload: []byte{0, 30}})
		tr.notePeerRTT(Frame{PathID: 2, Flags: FlagKeepalive, Payload: []byte{1, 154}})
		if isShed {
			shed(tr, 2)
		}
		now := time.Now()
		for i := 0; i < 5; i++ {
			tr.adapt(now.Add(time.Duration(i) * adaptInterval))
		}
		tr.rxMu.Lock()
		defer tr.rxMu.Unlock()
		return tr.reassembler.reorderDeadline
	}
	if got := deadline(false); got <= 250*time.Millisecond {
		t.Fatalf("both legs carry and the deadline stayed at %v: this test shows nothing", got)
	}
	if got := deadline(true); got != 250*time.Millisecond {
		t.Errorf("the shed leg widened the deadline to %v, want 250ms", got)
	}
}
