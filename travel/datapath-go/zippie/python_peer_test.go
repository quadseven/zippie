package zippie

import (
	"encoding/binary"
	"encoding/json"
	"net"
	"net/netip"
	"testing"
	"time"
)

// What the PYTHON home end needs from a Go travel end, beyond the frame bytes
// the shared vectors pin (#733). Each expected value comes from
// travel/bond-agent/zippie/transport.py, named beside it.

var anySource = netip.MustParseAddrPort("192.0.2.1:5000")

// tappedLeg returns a transport with one leg whose far end is a socket the test
// reads, plus that socket.
func tappedLeg(t *testing.T, weight int) (*Transport, *link, *net.UDPConn) {
	t.Helper()
	far, err := net.ListenUDP("udp4", &net.UDPAddr{IP: net.IPv4(127, 0, 0, 1)})
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { far.Close() })
	tr := newTestTransport(t)
	ep := LinkEndpoint{PathID: 1, Name: "wan", Remote: far.LocalAddr().(*net.UDPAddr), Weight: weight}
	if err := tr.AddLink(ep); err != nil {
		t.Fatal(err)
	}
	return tr, tr.links[1], far
}

func readFrame(t *testing.T, far *net.UDPConn) (Frame, int, *net.UDPAddr) {
	t.Helper()
	buf := make([]byte, 2048)
	if err := far.SetReadDeadline(time.Now().Add(2 * time.Second)); err != nil {
		t.Fatal(err)
	}
	n, from, err := far.ReadFromUDP(buf)
	if err != nil {
		t.Fatalf("nothing arrived at the far end: %v", err)
	}
	f, err := Unpack(buf[:n])
	if err != nil {
		t.Fatal(err)
	}
	return f, n, from
}

func legReport(t *testing.T, tr *Transport, id string) LegReport {
	t.Helper()
	leg, ok := tr.LegReports()[id]
	if !ok {
		t.Fatalf("no report for leg %s", id)
	}
	return leg
}

// Home shares its downstream by the round trip each probe carries
// (transport.py _answer_control). Without it every leg gets an equal share.
func TestAProbeCarriesTheLastRoundTrip(t *testing.T) {
	t.Parallel()
	tr, _, far := tappedLeg(t, 100)
	tr.SendKeepalives()
	if f, _, _ := readFrame(t, far); len(f.Payload) != 0 {
		t.Fatalf("a probe with nothing measured carries %x, want no payload", f.Payload)
	}
	tr.linkMu.Lock()
	tr.linkRTT[1] = 42 * time.Millisecond
	tr.linkMu.Unlock()
	tr.SendKeepalives()
	// 002a is the payload of the shared vector "keepalive carrying an rtt".
	if f, _, _ := readFrame(t, far); len(f.Payload) != 2 || binary.BigEndian.Uint16(f.Payload) != 0x002a {
		t.Fatalf("probe payload = %x, want 002a", f.Payload)
	}
}

// #334: a restarted home only answers, so the answer to an outstanding probe
// has to be enough to follow it. An unsolicited keepalive is not.
func TestARestartedHomeIsFollowedOnAnAnsweredProbeOnly(t *testing.T) {
	t.Parallel()
	tr, l, _ := tappedLeg(t, 100)
	accept := func(f Frame) bool {
		tr.rxMu.Lock()
		defer tr.rxMu.Unlock()
		return tr.acceptEpochLocked(f, l, nil)
	}
	quiet := func() {
		tr.rxMu.Lock()
		tr.lastGoodFrame = time.Now().Add(-epochTakeoverIdle - time.Second)
		tr.rxMu.Unlock()
	}
	if !accept(Frame{Epoch: 100}) {
		t.Fatal("the first frame of all was refused")
	}
	tr.SendKeepalives()
	tr.linkMu.RLock()
	probe := tr.kaProbe
	tr.linkMu.RUnlock()
	reply := Frame{Seq: probe, PathID: 1, Epoch: 200, Flags: FlagKeepalive | FlagKeepaliveReply}

	if accept(reply) {
		t.Fatal("a live stream was taken over by an answered probe")
	}
	quiet()
	if accept(Frame{Seq: probe, PathID: 1, Epoch: 200, Flags: FlagKeepalive}) {
		t.Fatal("an unsolicited keepalive claimed a restart")
	}
	wrong := reply
	wrong.Seq = probe + 1000
	if accept(wrong) {
		t.Fatal("a reply to a probe nobody sent claimed a restart")
	}
	if !accept(reply) {
		t.Fatal("a restarted home that answered our probe was refused")
	}
	// The probe that proved it must still be there to be timed.
	tr.creditLink(l, anySource, probe, true)
	if leg := legReport(t, tr, "1"); leg.RTTMs == nil || leg.ReplyID == nil || *leg.ReplyID != probe {
		t.Fatalf("the answered probe was not measured: %+v", leg)
	}
}

// A leg the agent holds at zero and unhealthy must not turn healthy because it
// received something (transport.py _credit_leg).
func TestReceivingDoesNotReviveAHeldLeg(t *testing.T) {
	t.Parallel()
	for _, tc := range []struct {
		weight int
		want   bool
	}{{0, false}, {50, true}} {
		tr, l, _ := tappedLeg(t, tc.weight)
		tr.SetLinkHealth(1, false)
		tr.creditLink(l, anySource, 0, false)
		tr.linkMu.RLock()
		ps, _ := tr.scheduler.Path(1)
		tr.linkMu.RUnlock()
		if ps.Healthy != tc.want {
			t.Errorf("weight %d: healthy = %t after a receive, want %t", tc.weight, ps.Healthy, tc.want)
		}
	}
}

// Sizes from transport.py _wireguard_client_bytes_estimate: a handshake
// initiation is type 1 and 148 bytes, an empty data packet type 4 and 32, and
// anything longer carries its length minus 32.
func TestWireGuardOverheadIsNotClientTraffic(t *testing.T) {
	t.Parallel()
	packet := func(kind byte, size int) []byte {
		p := make([]byte, size)
		p[0] = kind
		return p
	}
	for _, tc := range []struct {
		name   string
		packet []byte
		bytes  int
		client bool
	}{
		{"initiation", packet(1, 148), 0, false},
		{"response", packet(2, 92), 0, false},
		{"cookie", packet(3, 64), 0, false},
		{"persistent keepalive", packet(4, 32), 0, false},
		{"data", packet(4, 132), 100, true},
		{"a control type at another length", packet(1, 149), 149, true},
		{"a raw IPv4 packet", packet(0x45, 148), 148, true},
		{"too short to say", []byte{4}, 1, true},
	} {
		got, client := clientBytes(tc.packet)
		if got != tc.bytes || client != tc.client {
			t.Errorf("%s: (%d, %t), want (%d, %t)", tc.name, got, client, tc.bytes, tc.client)
		}
	}
}

func TestOverheadGoesOnceAndLeavesTheBondIdle(t *testing.T) {
	t.Parallel()
	tr, _, far := tappedLeg(t, 100)
	if err := tr.AddLink(LinkEndpoint{PathID: 2, Name: "b", Remote: mustSink(t), Weight: 50}); err != nil {
		t.Fatal(err)
	}
	go tr.Run()
	wg, err := net.DialUDP("udp4", nil, tr.LocalAddr())
	if err != nil {
		t.Fatal(err)
	}
	defer wg.Close()
	tr.lastClientNano.Store(time.Now().Add(-time.Hour).UnixNano())

	handshake := make([]byte, 148)
	handshake[0] = 1
	if _, err := wg.Write(handshake); err != nil {
		t.Fatal(err)
	}
	// Two healthy legs, and small enough to duplicate: only the overhead rule
	// makes this one copy.
	if f, _, _ := readFrame(t, far); f.IsDuplicate() {
		t.Fatal("a handshake was duplicated")
	}
	snap := tr.StatsSnapshot()
	if idle := snap["client_idle_s"].(float64); idle < 3000 {
		t.Fatalf("client_idle_s = %v after a handshake, want about an hour", idle)
	}
	if got := snap["classifier"].(map[string]uint64)["overhead"]; got != 1 {
		t.Fatalf("classifier.overhead = %d, want 1", got)
	}

	data := make([]byte, 132)
	data[0] = 4
	if _, err := wg.Write(data); err != nil {
		t.Fatal(err)
	}
	waitFor(t, "100 client bytes counted once", func() bool {
		s := tr.StatsSnapshot()
		return s["client_payload_bytes"].(uint64) == 100 && s["client_idle_s"].(float64) < 5
	})
}

// Metered bytes include the 28 bytes of IPv4 and UDP header the socket does not
// show (transport.py _IPV4_UDP_HEADER_BYTES), and outlive the link: the usage
// ledger counts a leg's month across its comings and goings.
func TestLegBytesCountTheWireAndOutliveTheLink(t *testing.T) {
	t.Parallel()
	tr, _, far := tappedLeg(t, 100)
	go tr.Run()
	tr.SendKeepalives()
	probe, n, from := readFrame(t, far)
	reply := Frame{Seq: probe.Seq, PathID: 1, Epoch: 9, Flags: FlagKeepalive | FlagKeepaliveReply}.Pack()
	if _, err := far.WriteToUDP(reply, from); err != nil {
		t.Fatal(err)
	}
	want := func(leg LegReport) bool {
		return leg.TxBytes == uint64(n+28) && leg.RxBytes == uint64(len(reply)+28)
	}
	waitFor(t, "the probe and its answer counted", func() bool { return want(tr.LegReports()["1"]) })
	tr.RemoveLink(1)
	if leg := legReport(t, tr, "1"); leg.Linked || !want(leg) || leg.RTTMs != nil || leg.RxAgeS != nil {
		t.Fatalf("after removal: %+v, want the bytes and no live facts", leg)
	}
	tr.ForgetLink(1)
	if leg, ok := tr.LegReports()["1"]; ok {
		t.Fatalf("a forgotten leg still reports %+v", leg)
	}
}

// transport.py link_loss_pct: the share of the last 40 resolved probes that
// went unanswered, kept across a remove (#115) and dropped by a forget (#163).
func TestLossIsJudgedOnResolvedProbesAndSurvivesRemoval(t *testing.T) {
	t.Parallel()
	tr, l, far := tappedLeg(t, 100)
	if leg := legReport(t, tr, "1"); leg.LossPct != nil || leg.LossResolutionPct != nil {
		t.Fatalf("a leg with no evidence reports a loss: %+v", leg)
	}
	for i := 0; i < 4; i++ {
		tr.SendKeepalives()
	}
	// Answering the fourth settles all four: three lost, one answered.
	tr.creditLink(l, anySource, 4, true)
	check := func(when string) {
		t.Helper()
		leg := legReport(t, tr, "1")
		if leg.LossPct == nil || *leg.LossPct != 75 || *leg.LossResolutionPct != 25 {
			t.Fatalf("%s: %+v, want 75%% lost at a resolution of 25%%", when, leg)
		}
	}
	check("after four probes")
	ep := l.ep
	tr.RemoveLink(1)
	check("after removal")
	ep.Remote = far.LocalAddr().(*net.UDPAddr)
	if err := tr.AddLink(ep); err != nil {
		t.Fatal(err)
	}
	check("after adoption again")
	tr.RemoveLink(1)
	tr.ForgetLink(1)
	if err := tr.AddLink(ep); err != nil {
		t.Fatal(err)
	}
	if leg := legReport(t, tr, "1"); leg.LossPct != nil {
		t.Fatalf("a new owner inherited the old loss: %+v", leg)
	}
}

// A leg that never answers loses a probe each time a ninth goes out.
func TestAProbeEightBehindCountsAsLost(t *testing.T) {
	t.Parallel()
	tr, _, _ := tappedLeg(t, 100)
	for i := 0; i < kaOutstandingMax; i++ {
		tr.SendKeepalives()
	}
	if leg := legReport(t, tr, "1"); leg.LossPct != nil {
		t.Fatalf("%d outstanding probes already read as loss: %+v", kaOutstandingMax, leg)
	}
	tr.SendKeepalives()
	if leg := legReport(t, tr, "1"); leg.LossPct == nil || *leg.LossPct != 100 {
		t.Fatalf("loss = %+v, want 100", leg)
	}
}

// The stats document has to hold every key the Python one does, because the
// agent publishes it unchanged. The keys are those of transport.py stats_dict
// and of the as_dict methods it calls.
func TestStatsDocumentHasEveryPythonKey(t *testing.T) {
	t.Parallel()
	tr, err := New(Config{
		LocalBind: &net.UDPAddr{IP: net.IPv4(127, 0, 0, 1)}, Classifier: DefaultClassifierConfig(),
		Epoch: 7, AdaptiveRecovery: true,
	})
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(tr.Close)
	raw, err := json.Marshal(tr.StatsSnapshot())
	if err != nil {
		t.Fatal(err)
	}
	var doc map[string]any
	if err := json.Unmarshal(raw, &doc); err != nil {
		t.Fatal(err)
	}
	for _, key := range []string{
		"links", "healthy", "peer_silent_s", "client_payload_bytes", "client_idle_s",
		"gap_depth", "buffered", "loop_us",
	} {
		if _, ok := doc[key].(float64); !ok {
			t.Errorf("%s = %v, want a number", key, doc[key])
		}
	}
	for section, keys := range map[string][]string{
		"transport": {
			"sent", "received", "send_errors", "malformed", "nacks_received", "no_path", "rate_limited",
			"client_payload_tx_bytes", "client_payload_rx_bytes", "unauthenticated",
			"leg_receive_drops", "local_receive_drops", "send_buffer_full", "local_send_errors",
		},
		"reassembly": {
			"delivered", "delivered_bytes", "duplicates_dropped", "too_late_dropped", "overtaken", "gaps_abandoned",
			"lost_estimate", "stream_restarts", "implausible_seq", "reanchors",
		},
		"retransmit": {"resent", "expired", "unanswerable", "refused"},
		"nacks": {
			"nacks_sent", "abandoned", "dropped", "reordered", "capped", "recovery_count",
			"recovery_total_ms", "recovery_max_ms",
		},
		"recovery":   {"increases", "decreases", "reorder_deadline_ms"},
		"classifier": {"single", "spray", "duplicate", "duplicate_pct", "overhead"},
	} {
		got, _ := doc[section].(map[string]any)
		for _, key := range keys {
			if _, ok := got[key]; !ok {
				t.Errorf("%s has no %q", section, key)
			}
		}
	}
}

// A peer that vanishes causes no send error, so the scheduler still calls its
// leg healthy. The count must not (transport.py stats_dict, #4).
func TestHealthyCountsOnlyLegsThePeerStillReaches(t *testing.T) {
	t.Parallel()
	tr, _, _ := tappedLeg(t, 100)
	if got := tr.StatsSnapshot()["healthy"]; got != 1 {
		t.Fatalf("healthy = %v on a fresh leg, want 1", got)
	}
	tr.linkMu.Lock()
	tr.linkRX[1] = time.Now().Add(-31 * time.Second) // PEER_SILENT_S is 30
	tr.linkMu.Unlock()
	snap := tr.StatsSnapshot()
	if snap["healthy"] != 0 || snap["peer_silent_s"].(float64) < 31 {
		t.Fatalf("healthy = %v, peer_silent_s = %v; want 0 and at least 31", snap["healthy"], snap["peer_silent_s"])
	}
}

func TestControlStatsCarryEveryLegAndForgetClearsOne(t *testing.T) {
	t.Parallel()
	tr, l, _ := tappedLeg(t, 100)
	tr.SendKeepalives()
	tr.creditLink(l, anySource, 1, true)
	srv := &ControlServer{tr: tr, role: "travel"}
	ask := func(line string) map[string]any {
		raw, err := json.Marshal(srv.dispatch([]byte(line)))
		if err != nil {
			t.Fatal(err)
		}
		var out map[string]any
		if err := json.Unmarshal(raw, &out); err != nil {
			t.Fatal(err)
		}
		return out
	}
	got := ask(`{"cmd":"stats"}`)
	leg, _ := got["legs"].(map[string]any)["1"].(map[string]any)
	for _, key := range []string{"rtt_ms", "reply_id", "rx_age_s", "loss_pct", "loss_resolution_pct", "tx_bytes", "rx_bytes"} {
		if _, ok := leg[key].(float64); !ok {
			t.Errorf("leg reply %s = %v, want a number", key, leg[key])
		}
	}
	if got["epoch"] != float64(7) {
		t.Errorf("epoch = %v, want 7, so a restart is visible in the same reply", got["epoch"])
	}
	for _, bad := range []string{`{"cmd":"forget_link"}`, `{"cmd":"forget_link","path_id":256}`, `{"cmd":"forget_link","path_id":-1}`} {
		if r := ask(bad); r["ok"] != false {
			t.Errorf("%s was accepted", bad)
		}
	}
	tr.RemoveLink(1)
	if r := ask(`{"cmd":"forget_link","path_id":1}`); r["ok"] != true {
		t.Fatalf("forget_link: %v", r)
	}
	if legs, _ := ask(`{"cmd":"stats"}`)["legs"].(map[string]any); len(legs) != 0 {
		t.Errorf("legs after forget = %v, want none", legs)
	}
}
