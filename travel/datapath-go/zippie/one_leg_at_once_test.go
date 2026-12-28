package zippie

import (
	"errors"
	"net"
	"os"
	"slices"
	"strings"
	"testing"
	"time"
)

// #648. With exactly one leg carrying, a gap is a loss rather than a slow leg,
// so an end that was given the setting hands every packet up as it arrives and
// keeps a marker where it was. Two legs carrying again put the order back.

// ---- the reassembler -------------------------------------------------------

func atOnce(now *time.Time) *Reassembler {
	r := NewReassembler(150 * time.Millisecond)
	r.deliverAtOnce = true
	r.now = func() time.Time { return *now }
	return r
}

func TestAtOnceHandsEveryPacketUpAsItArrives(t *testing.T) {
	t.Parallel()
	r := atOnce(&time.Time{})
	if got := texts(push(r, 0, "a")); !slices.Equal(got, []string{"a"}) {
		t.Fatalf("first packet gave %q", got)
	}
	if got := texts(push(r, 2, "c")); !slices.Equal(got, []string{"c"}) {
		t.Fatalf("a packet behind a gap gave %q, want it at once", got)
	}
	if got := texts(push(r, 3, "d")); !slices.Equal(got, []string{"d"}) {
		t.Fatalf("a second packet behind the gap gave %q, want it at once", got)
	}
	if r.Stats.Delivered != 3 {
		t.Fatalf("delivered %d, want 3", r.Stats.Delivered)
	}
}

func TestAtOnceKeepsAMarkerUntilTheGapCloses(t *testing.T) {
	t.Parallel()
	r := atOnce(&time.Time{})
	push(r, 0, "a")
	push(r, 2, "c")
	push(r, 3, "d")
	if r.Buffered() != 2 {
		t.Fatalf("%d markers held, want one for each handed-up packet", r.Buffered())
	}
	if got := texts(push(r, 1, "b")); !slices.Equal(got, []string{"b"}) {
		t.Fatalf("closing the gap gave %q, want only the packet that was missing", got)
	}
	if r.Buffered() != 0 || r.Stats.Delivered != 4 || r.Stats.Overtaken != 2 {
		t.Fatalf("%d held, %d delivered, %d overtaken; want 0, 4, 2",
			r.Buffered(), r.Stats.Delivered, r.Stats.Overtaken)
	}
}

func TestAtOnceKeepsAMarkerUntilTheGapExpires(t *testing.T) {
	t.Parallel()
	now := time.Unix(1000, 0)
	r := atOnce(&now)
	push(r, 0, "a")
	push(r, 2, "c")
	if got := r.Tick(nil); len(got) != 0 || r.Buffered() != 1 {
		t.Fatalf("before the deadline the tick gave %q and held %d, want nothing and 1", got, r.Buffered())
	}
	now = now.Add(150 * time.Millisecond)
	if got := r.Tick(nil); len(got) != 0 {
		t.Fatalf("the deadline handed up %q again", got)
	}
	if r.Buffered() != 0 || r.Stats.GapsAbandoned != 1 || r.Stats.LostEstimate != 1 {
		t.Fatalf("%d held, %d gaps given up, %d lost; want 0, 1, 1",
			r.Buffered(), r.Stats.GapsAbandoned, r.Stats.LostEstimate)
	}
}

func TestAtOnceMarkersAreBounded(t *testing.T) {
	t.Parallel()
	r := atOnce(&time.Time{})
	r.maxBuffered = 16
	push(r, 0, "a")
	for seq := uint64(2); seq < 60; seq++ {
		push(r, seq, "x")
	}
	if r.Stats.Delivered != 59 {
		t.Fatalf("delivered %d, want every packet that arrived", r.Stats.Delivered)
	}
	if r.Buffered() > 16 || r.Stats.GapsAbandoned == 0 {
		t.Fatalf("%d markers held and %d gaps given up, want at most 16 and at least one",
			r.Buffered(), r.Stats.GapsAbandoned)
	}
}

func TestAtOnceDoesNotHandUpTwice(t *testing.T) {
	t.Parallel()
	now := time.Unix(1000, 0)
	r := atOnce(&now)
	push(r, 0, "a")
	push(r, 2, "c")
	if got := push(r, 2, "again"); len(got) != 0 || r.Stats.DuplicatesDropped != 1 {
		t.Fatalf("a second copy gave %q and %d duplicates dropped", got, r.Stats.DuplicatesDropped)
	}
	now = now.Add(150 * time.Millisecond)
	if got := r.Tick(nil); len(got) != 0 {
		t.Fatalf("the deadline handed up %q again", got)
	}
}

func TestWithoutAtOnceAPacketBehindAGapIsHeld(t *testing.T) {
	t.Parallel()
	r := NewReassembler(150 * time.Millisecond)
	push(r, 0, "a")
	if got := push(r, 2, "c"); len(got) != 0 {
		t.Fatalf("handed up early with the setting off: %q", got)
	}
}

// ---- the transport, over real sockets --------------------------------------

// legEnd is a travel end whose links have a real socket each, and a socket
// standing in for WireGuard that receives what the transport hands up.
type legEnd struct {
	tr  *Transport
	wg  *net.UDPConn
	far []*net.UDPConn
}

func newLegEnd(t *testing.T, on bool, deadline time.Duration) *legEnd {
	t.Helper()
	tr, err := New(Config{
		LocalBind:             &net.UDPAddr{IP: net.IPv4(127, 0, 0, 1), Port: 0},
		Classifier:            DefaultClassifierConfig(),
		Epoch:                 7,
		ReorderDeadline:       deadline,
		DeliverAtOnceOnOneLeg: on,
	})
	if err != nil {
		t.Fatalf("transport: %v", err)
	}
	t.Cleanup(tr.Close)
	wg, err := net.ListenUDP("udp4", &net.UDPAddr{IP: net.IPv4(127, 0, 0, 1)})
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { wg.Close() })
	tr.wgPeer.Store(wg.LocalAddr().(*net.UDPAddr))
	e := &legEnd{tr: tr, wg: wg}
	e.addLeg(t)
	return e
}

func (e *legEnd) addLeg(t *testing.T) {
	t.Helper()
	far, err := net.ListenUDP("udp4", &net.UDPAddr{IP: net.IPv4(127, 0, 0, 1)})
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { far.Close() })
	id := uint8(len(e.far))
	e.far = append(e.far, far)
	ep := LinkEndpoint{PathID: id, Name: "leg", Remote: far.LocalAddr().(*net.UDPAddr), Weight: 1}
	if err := e.tr.AddLink(ep); err != nil {
		t.Fatal(err)
	}
}

func (e *legEnd) send(t *testing.T, leg uint8, seq uint64, payload string, flags uint8) {
	t.Helper()
	f := Frame{Seq: seq, PathID: leg, Epoch: 7, Flags: flags, Payload: []byte(payload)}
	to := e.tr.links[leg].conn.LocalAddr().(*net.UDPAddr)
	if _, err := e.far[leg].WriteToUDP(f.Pack(), to); err != nil {
		t.Fatal(err)
	}
}

func (e *legEnd) receive(t *testing.T) string {
	t.Helper()
	if err := e.wg.SetReadDeadline(time.Now().Add(2 * time.Second)); err != nil {
		t.Fatal(err)
	}
	buf := make([]byte, 2048)
	n, err := e.wg.Read(buf)
	if err != nil {
		t.Fatalf("nothing reached the tunnel: %v", err)
	}
	return string(buf[:n])
}

func (e *legEnd) expectNothing(t *testing.T) {
	t.Helper()
	if err := e.wg.SetReadDeadline(time.Now().Add(200 * time.Millisecond)); err != nil {
		t.Fatal(err)
	}
	buf := make([]byte, 2048)
	if n, err := e.wg.Read(buf); err == nil {
		t.Fatalf("%q reached the tunnel", buf[:n])
	} else if !errors.Is(err, os.ErrDeadlineExceeded) {
		t.Fatal(err)
	}
}

// waitBuffered waits until the readers have pushed what was sent, which is
// when the reassembler holds exactly want packets or markers.
func (e *legEnd) waitBuffered(t *testing.T, want int) {
	t.Helper()
	var got int
	for deadline := time.Now().Add(2 * time.Second); ; time.Sleep(time.Millisecond) {
		e.tr.rxMu.Lock()
		got = e.tr.reassembler.Buffered()
		e.tr.rxMu.Unlock()
		if got == want || time.Now().After(deadline) {
			break
		}
	}
	if got != want {
		t.Fatalf("%d packets or markers held, want %d", got, want)
	}
}

// pending is how many missing sequences the end is still going to ask the far
// end for.
func (e *legEnd) pending(t *testing.T) int {
	t.Helper()
	e.tr.rxMu.Lock()
	defer e.tr.rxMu.Unlock()
	return e.tr.nacks.Pending()
}

func (e *legEnd) stats(t *testing.T) ReassemblerStats {
	t.Helper()
	e.tr.rxMu.Lock()
	defer e.tr.rxMu.Unlock()
	return e.tr.reassembler.Stats
}

func TestOneLegDeliversAcrossALoss(t *testing.T) {
	e := newLegEnd(t, true, 30*time.Second)
	e.send(t, 0, 0, "a", 0)
	e.send(t, 0, 1, "b", 0)
	e.send(t, 0, 3, "d", 0) // 2 is lost
	e.send(t, 0, 4, "e", 0)
	for _, want := range []string{"a", "b", "d", "e"} {
		if got := e.receive(t); got != want {
			t.Fatalf("the tunnel got %q, want %q", got, want)
		}
	}
	if got := e.pending(t); got != 1 {
		t.Fatalf("%d sequences still asked for, want the lost packet", got)
	}
}

func TestALateRepairIsNotDeliveredTwice(t *testing.T) {
	e := newLegEnd(t, true, 30*time.Second)
	e.send(t, 0, 0, "a", 0)
	e.send(t, 0, 1, "b", 0)
	e.send(t, 0, 3, "d", 0)
	e.send(t, 0, 4, "e", 0)
	for _, want := range []string{"a", "b", "d", "e"} {
		if got := e.receive(t); got != want {
			t.Fatalf("the tunnel got %q, want %q", got, want)
		}
	}
	e.send(t, 0, 2, "c", FlagRetransmit)
	if got := e.receive(t); got != "c" {
		t.Fatalf("the repair came out as %q, want c", got)
	}
	e.send(t, 0, 2, "c", FlagRetransmit)
	e.expectNothing(t)
	if s := e.stats(t); s.DuplicatesDropped != 1 || s.GapsAbandoned != 0 {
		t.Fatalf("%d duplicates dropped and %d gaps given up, want 1 and 0",
			s.DuplicatesDropped, s.GapsAbandoned)
	}
}

func TestASecondCarryingLegRestoresOrder(t *testing.T) {
	e := newLegEnd(t, true, 30*time.Second)
	e.send(t, 0, 0, "a", 0)
	e.send(t, 0, 1, "b", 0)
	e.send(t, 0, 3, "d", 0)
	for _, want := range []string{"a", "b", "d"} {
		if got := e.receive(t); got != want {
			t.Fatalf("the tunnel got %q, want %q", got, want)
		}
	}
	e.addLeg(t)
	e.send(t, 1, 5, "f", 0)
	e.send(t, 0, 4, "e", 0)
	// Two are held and the marker for d is still in place.
	e.waitBuffered(t, 3)
	e.expectNothing(t)
	// The packet that was lost closes the gap, and both come out in order even
	// though f arrived first.
	e.send(t, 0, 2, "c", 0)
	for _, want := range []string{"c", "e", "f"} {
		if got := e.receive(t); got != want {
			t.Fatalf("the tunnel got %q, want %q", got, want)
		}
	}
}

func TestWithoutTheSettingOneLegDeliversInOrder(t *testing.T) {
	e := newLegEnd(t, false, 30*time.Second)
	e.send(t, 0, 0, "a", 0)
	e.send(t, 0, 1, "b", 0)
	e.send(t, 0, 3, "d", 0)
	for _, want := range []string{"a", "b"} {
		if got := e.receive(t); got != want {
			t.Fatalf("the tunnel got %q, want %q", got, want)
		}
	}
	e.waitBuffered(t, 1)
	e.expectNothing(t)
	if out, _ := e.tr.tickOnce(nil, nil); len(out) != 0 {
		t.Fatalf("a tick before the deadline released %q", out)
	}
	if s := e.stats(t); s.GapsAbandoned != 0 || s.Delivered != 2 {
		t.Fatalf("%d gaps given up and %d delivered, want 0 and 2", s.GapsAbandoned, s.Delivered)
	}
}

func TestLosingALegDownToOneReleasesHeldPacketsOnce(t *testing.T) {
	e := newLegEnd(t, true, 30*time.Second)
	e.addLeg(t)
	e.send(t, 0, 0, "a", 0)
	e.send(t, 0, 1, "b", 0)
	// Read before the other leg sends: whichever reader pushes first sets the
	// stream's origin, and a packet from leg 1 that got there first would make
	// a and b too late.
	for _, want := range []string{"a", "b"} {
		if got := e.receive(t); got != want {
			t.Fatalf("the tunnel got %q, want %q", got, want)
		}
	}
	e.send(t, 1, 3, "d", 0)
	e.send(t, 1, 4, "e", 0)
	e.waitBuffered(t, 2)
	if out, _ := e.tr.tickOnce(nil, nil); len(out) != 0 {
		t.Fatalf("two legs carry, and a tick released %q", out)
	}

	e.tr.RemoveLink(1)
	if out, _ := e.tr.tickOnce(nil, nil); !slices.Equal(texts(out), []string{"d", "e"}) {
		t.Fatalf("the next tick released %q, want d and e in order", out)
	}
	if out, _ := e.tr.tickOnce(nil, nil); len(out) != 0 {
		t.Fatalf("a later tick released %q again", out)
	}
	if got := e.pending(t); got != 1 {
		t.Fatalf("%d sequences still asked for, want the gap in front", got)
	}
}

// The ticker sleeps until the next deadline, so the leg going must wake it:
// the deadline here is far longer than the wait below.
func TestLosingALegWakesTheTicker(t *testing.T) {
	e := newLegEnd(t, true, 30*time.Second)
	e.addLeg(t)
	e.tr.Start()
	e.send(t, 0, 0, "a", 0)
	e.send(t, 0, 1, "b", 0)
	for _, want := range []string{"a", "b"} {
		if got := e.receive(t); got != want {
			t.Fatalf("the tunnel got %q, want %q", got, want)
		}
	}
	e.send(t, 1, 3, "d", 0)
	e.send(t, 1, 4, "e", 0)
	e.waitBuffered(t, 2)
	e.tr.RemoveLink(1)
	for _, want := range []string{"d", "e"} {
		if got := e.receive(t); got != want {
			t.Fatalf("the tunnel got %q, want %q", got, want)
		}
	}
}

func TestTravelHandsTheSettingToTheReassembler(t *testing.T) {
	travel, err := NewTravel(TravelConfig{Local: freeUDPAddr(t), DeliverAtOnceOnOneLeg: true})
	if err != nil {
		t.Fatal(err)
	}
	defer travel.Close()
	if err := travel.AddLink(LinkEndpoint{PathID: 0, Name: "a", Remote: freeUDPAddr(t)}); err != nil {
		t.Fatal(err)
	}
	travel.tickOnce(nil, nil)
	if !travel.reassembler.deliverAtOnce {
		t.Fatal("one leg carries and the setting is on, and the reassembler was not told")
	}
}

// The Go home end listens on one socket and keeps one path, so it cannot tell
// how many legs the far end has. It refuses the setting rather than reading
// every bond as a single leg.
func TestTheHomeRoleRefusesTheSetting(t *testing.T) {
	_, err := NewHome(HomeConfig{
		Listen:                freeUDPAddr(t),
		Local:                 freeUDPAddr(t),
		WGServer:              freeUDPAddr(t),
		DeliverAtOnceOnOneLeg: true,
	})
	if err == nil {
		t.Fatal("home started with the setting on")
	}
	if !strings.Contains(err.Error(), "deliver-at-once-on-one-leg") {
		t.Fatalf("the refusal does not name the setting: %v", err)
	}
}
