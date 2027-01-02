package zippie

import (
	"encoding/binary"
	"net"
	"net/netip"
	"slices"
	"syscall"
	"testing"
	"time"
)

// far is a home that answers probes on one leg, unless it is mute.
type far struct {
	conn   *net.UDPConn
	mute   chan bool
	data   chan time.Time
	rested chan struct{}
	any    chan []byte
}

func newFar(t *testing.T, epoch uint32) *far {
	t.Helper()
	conn, err := net.ListenUDP("udp4", &net.UDPAddr{IP: net.IPv4(127, 0, 0, 1)})
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { conn.Close() })
	f := &far{conn: conn, mute: make(chan bool, 1), data: make(chan time.Time, 4096),
		rested: make(chan struct{}, 64), any: make(chan []byte, 4096)}
	go func() {
		buf, mute := make([]byte, 2048), false
		for {
			n, from, err := conn.ReadFromUDP(buf)
			if err != nil {
				return
			}
			select {
			case mute = <-f.mute:
			default:
			}
			f.any <- slices.Clone(buf[:n])
			if mute {
				continue
			}
			frame, err := Unpack(buf[:n])
			if err != nil {
				continue
			}
			if !frame.IsKeepalive() {
				f.data <- time.Now()
				continue
			}
			if len(frame.Payload) == 9 {
				f.rested <- struct{}{}
			}
			conn.WriteToUDP(Frame{Seq: frame.Seq, PathID: frame.PathID, Epoch: epoch,
				Flags: FlagKeepalive | FlagKeepaliveReply}.Pack(), from)
		}
	}()
	return f
}

func (f *far) spec(id int, reserve bool, weight int) LinkSpec {
	return LinkSpec{PathID: id, Name: "leg", Remote: f.conn.LocalAddr().String(),
		Weight: weight, Healthy: true, Reserve: reserve}
}

// takeoverBond is a running bond of one carrying leg and one reserve, with a
// packet going out every 20 ms, as in a call. sync repeats the agent's last word.
func takeoverBond(t *testing.T, after time.Duration) (tr *Transport, first, reserve *far, sync func()) {
	t.Helper()
	tr, err := NewTravel(TravelConfig{Local: &net.UDPAddr{IP: net.IPv4(127, 0, 0, 1)}, TakeoverAfter: after})
	if err != nil {
		t.Fatal(err)
	}
	first, reserve = newFar(t, 7), newFar(t, 7)
	sync = func() {
		if _, err := tr.SyncLinks([]LinkSpec{first.spec(1, false, 100), reserve.spec(2, true, 0)}); err != nil {
			t.Error(err)
		}
	}
	sync()
	tr.Start()
	stop := make(chan struct{})
	t.Cleanup(func() { close(stop); tr.Close() })
	wg, err := net.DialUDP("udp4", nil, tr.LocalAddr())
	if err != nil {
		t.Fatal(err)
	}
	go func() {
		defer wg.Close()
		tick := time.NewTicker(20 * time.Millisecond)
		defer tick.Stop()
		for {
			select {
			case <-stop:
				return
			case <-tick.C:
				wg.Write(make([]byte, 100))
			}
		}
	}()
	return tr, first, reserve, sync
}

func TestAReserveCarriesWithinASecondOfSilenceAndRestsAgain(t *testing.T) {
	tr, first, reserve, sync := takeoverBond(t, 500*time.Millisecond)
	time.Sleep(1200 * time.Millisecond)
	tr.SendKeepalives()
	sync()
	time.Sleep(50 * time.Millisecond) // that probe's answer is not the subject
	if n := len(reserve.any); n != 0 {
		t.Fatalf("%d datagrams on a reserve nobody needs", n)
	}

	first.mute <- true
	muted := time.Now()
	select {
	case at := <-reserve.data:
		if took := at.Sub(muted); took < 400*time.Millisecond || took > time.Second {
			t.Fatalf("the reserve carried after %v, want half a second and less than one", took)
		}
	case <-time.After(3 * time.Second):
		t.Fatal("the reserve never carried")
	}
	// The agent still calls the silent leg healthy, and says so every second.
	sync()
	for len(reserve.data) > 0 {
		<-reserve.data
	}
	time.Sleep(200 * time.Millisecond)
	if len(reserve.data) < 5 {
		t.Fatal("the agent's sync took the traffic back to a silent leg")
	}

	first.mute <- false
	select {
	case <-reserve.rested:
	case <-time.After(4 * time.Second):
		t.Fatal("home was never told that the reserve rests")
	}
	time.Sleep(300 * time.Millisecond)
	for len(reserve.any) > 0 {
		<-reserve.any
	}
	tr.SendKeepalives()
	time.Sleep(300 * time.Millisecond)
	if n := len(reserve.any); n != 0 {
		t.Fatalf("%d datagrams on the reserve after the leg came back", n)
	}
	if n := tr.Stats.Takeovers.Load(); n != 1 {
		t.Fatalf("%d takeovers, want 1", n)
	}
	// 40 fast probes went unanswered. As loss they would keep the leg out.
	if leg := tr.LegReports()["1"]; leg.LossPct != nil && *leg.LossPct > 0 {
		t.Fatalf("the takeover's own probes count as %v%% loss", *leg.LossPct)
	}
}

func TestPacketsWithoutAnAnswerAreNoSilence(t *testing.T) {
	// The far end sends nothing by itself here. Only probes get an answer.
	tr, _, reserve, _ := takeoverBond(t, 300*time.Millisecond)
	time.Sleep(2 * time.Second)
	if n := tr.Stats.Takeovers.Load(); n != 0 {
		t.Fatalf("%d takeovers on a leg that answers its probes", n)
	}
	if n := len(reserve.data); n != 0 {
		t.Fatalf("%d packets on the reserve", n)
	}
}

func TestATakeoverIsOffAtZero(t *testing.T) {
	tr, first, reserve, _ := takeoverBond(t, 0)
	first.mute <- true
	time.Sleep(1200 * time.Millisecond)
	if n := len(reserve.any); n != 0 || tr.Stats.Takeovers.Load() != 0 {
		t.Fatalf("%d datagrams on the reserve with the takeover off", n)
	}
}

func TestTheAgentsPromotionEndsATakeoverWithoutAGap(t *testing.T) {
	tr, first, reserve, _ := takeoverBond(t, 300*time.Millisecond)
	first.mute <- true
	select {
	case <-reserve.data:
	case <-time.After(3 * time.Second):
		t.Fatal("the reserve never carried")
	}
	if _, err := tr.SyncLinks([]LinkSpec{reserve.spec(2, false, 100)}); err != nil {
		t.Fatal(err)
	}
	time.Sleep(200 * time.Millisecond)
	for len(reserve.data) > 0 {
		<-reserve.data
	}
	time.Sleep(200 * time.Millisecond)
	if len(reserve.data) < 5 {
		t.Fatal("the promoted leg does not carry")
	}
	if len(reserve.rested) != 0 {
		t.Fatal("home was told that a carrying leg rests")
	}
}

func TestASlowLegGetsFourRoundTrips(t *testing.T) {
	tr, err := New(Config{LocalBind: &net.UDPAddr{IP: net.IPv4(127, 0, 0, 1)}, TakeoverAfter: 500 * time.Millisecond})
	if err != nil {
		t.Fatal(err)
	}
	defer tr.Close()
	first, reserve := newFar(t, 7), newFar(t, 7)
	if _, err := tr.SyncLinks([]LinkSpec{first.spec(1, false, 100), reserve.spec(2, true, 0)}); err != nil {
		t.Fatal(err)
	}
	first.mute <- true // an answer would come at the real time, not at the test's
	now := time.Now()
	tr.smoothRTT[1] = 200 * time.Millisecond
	for _, step := range []struct {
		at   time.Duration
		want uint64
	}{{0, 0}, {600 * time.Millisecond, 0}, {790 * time.Millisecond, 0}, {810 * time.Millisecond, 1}} {
		at := now.Add(time.Second + step.at)
		tr.lastPayloadNano.Store(at.UnixNano())
		tr.takeoverStep(at)
		if got := tr.Stats.Takeovers.Load(); got != step.want {
			t.Fatalf("%d takeovers after %v, want %d", got, step.at, step.want)
		}
	}
}

func TestAReserveCarriesAtOnceWhenNoLegCanAndPacketsGo(t *testing.T) {
	tr, err := New(Config{LocalBind: &net.UDPAddr{IP: net.IPv4(127, 0, 0, 1)}, TakeoverAfter: 500 * time.Millisecond})
	if err != nil {
		t.Fatal(err)
	}
	defer tr.Close()
	first, reserve := newFar(t, 7), newFar(t, 7)
	if _, err := tr.SyncLinks([]LinkSpec{first.spec(1, false, 100), reserve.spec(2, true, 0)}); err != nil {
		t.Fatal(err)
	}
	tr.SetLinkHealth(1, false)
	now := time.Now()
	tr.lastPayloadNano.Store(now.Add(-2 * time.Second).UnixNano())
	tr.takeoverStep(now)
	if n := tr.Stats.Takeovers.Load(); n != 0 {
		t.Fatal("a takeover although no packet has gone out for two seconds")
	}
	tr.lastPayloadNano.Store(now.UnixNano())
	tr.takeoverStep(now)
	if n := tr.Stats.Takeovers.Load(); n != 1 {
		t.Fatal("packets go nowhere while a reserve could carry them")
	}
}

// stepped is a bond without its watch: the test moves the clock.
func stepped(t *testing.T, legs int) (tr *Transport, fars []*far) {
	t.Helper()
	tr, err := New(Config{LocalBind: &net.UDPAddr{IP: net.IPv4(127, 0, 0, 1)}, TakeoverAfter: 500 * time.Millisecond})
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(tr.Close)
	specs := []LinkSpec{}
	for id := 1; id <= legs+1; id++ {
		f := newFar(t, 7)
		fars = append(fars, f)
		f.mute <- true // nothing arrives but what the test says
		if id <= legs {
			specs = append(specs, f.spec(id, false, 100))
		} else {
			specs = append(specs, f.spec(id, true, 0))
		}
	}
	if _, err := tr.SyncLinks(specs); err != nil {
		t.Fatal(err)
	}
	return tr, fars
}

func TestAFullSendBufferCallsTheReserveOnlyWhenItStaysFullAndSilent(t *testing.T) {
	tr, _ := stepped(t, 1)
	real := writeToUDPFn
	defer func() { writeToUDPFn = real }()
	writeToUDPFn = func(*net.UDPConn, []byte, *net.UDPAddr) (int, error) { return 0, syscall.ENOBUFS }
	start := time.Now()
	tr.linkMu.Lock()
	tr.linkRX[1] = start
	tr.linkMu.Unlock()
	took := time.Duration(0)
	for at := 20 * time.Millisecond; at <= 2*time.Second && took == 0; at += 20 * time.Millisecond {
		now := start.Add(at)
		tr.lastPayloadNano.Store(now.UnixNano())
		tr.sendOn(1, []byte("refused"))
		tr.takeoverStep(now)
		if tr.Stats.Takeovers.Load() > 0 {
			took = at
		}
	}
	// TakeoverAfter is half a second here, and the ticket of the takeover allows one.
	if took < 500*time.Millisecond || took > time.Second {
		t.Fatalf("the reserve was called after %v, want half a second to one", took)
	}
}

func TestALegThatAnsweredOnceAndDiedStaysOutAtTheReturn(t *testing.T) {
	tr, fars := stepped(t, 2)
	start := time.Now().Add(time.Second)
	step := func(after time.Duration, heard ...uint8) {
		at := start.Add(after)
		tr.linkMu.Lock()
		for _, id := range heard {
			tr.linkRX[id] = at
		}
		tr.linkMu.Unlock()
		tr.lastPayloadNano.Store(at.UnixNano())
		tr.takeoverStep(at)
	}
	step(0)
	step(600 * time.Millisecond)
	if tr.Stats.Takeovers.Load() != 1 {
		t.Fatal("no takeover")
	}
	step(700*time.Millisecond, 2, 3) // leg 2 answers once, the reserve works
	for at := 800 * time.Millisecond; at <= 2100*time.Millisecond; at += 100 * time.Millisecond {
		step(at, 1, 3)
	}
	carry := func(when string, want ...uint8) {
		t.Helper()
		tr.linkMu.Lock()
		defer tr.linkMu.Unlock()
		if got := tr.scheduler.carryingPaths(nil); !slices.Equal(got, want) {
			t.Fatalf("legs %v carry %s, want %v", got, when, want)
		}
	}
	// lastProbe is what home was told last on leg 2.
	lastProbe := func() (payload []byte) {
		time.Sleep(50 * time.Millisecond)
		for len(fars[1].any) > 0 {
			if f, err := Unpack(<-fars[1].any); err == nil && f.IsKeepalive() {
				payload = append([]byte{}, f.Payload...)
			}
		}
		return payload
	}
	carry("after the return", 1)
	// The agent goes on probing it, and calls it healthy until its own limit is over.
	lastProbe()
	tr.SendKeepalives()
	if got := lastProbe(); len(got) != 9 {
		t.Fatalf("an ordinary probe, payload %x, tells home to use the dead leg", got)
	}
	if _, err := tr.SyncLinks([]LinkSpec{
		fars[0].spec(1, false, 100), fars[1].spec(2, false, 100), fars[2].spec(3, true, 0),
	}); err != nil {
		t.Fatal(err)
	}
	carry("after the agent's sync", 1)

	tr.linkMu.RLock()
	l := tr.links[2]
	tr.linkMu.RUnlock()
	tr.creditLink(l, netip.AddrPort{}, 0, false)
	carry("after it was heard", 1, 2)
	step(2200 * time.Millisecond)
	if got := lastProbe(); got == nil || len(got) == 9 {
		t.Fatalf("payload %x, home was not told that the leg is in use again", got)
	}
}

// Home cannot tell a late packet of the reserve from a new use without the number.
func TestARestNoticeNamesTheNextPacket(t *testing.T) {
	tr, first, reserve, _ := takeoverBond(t, 300*time.Millisecond)
	first.mute <- true
	select {
	case <-reserve.data:
	case <-time.After(3 * time.Second):
		t.Fatal("the reserve never carried")
	}
	first.mute <- false
	select {
	case <-reserve.rested:
	case <-time.After(4 * time.Second):
		t.Fatal("the reserve was never told to rest")
	}
	time.Sleep(200 * time.Millisecond)
	tr.Close()
	last, notices := uint64(0), 0
	for len(reserve.any) > 0 {
		f, err := Unpack(<-reserve.any)
		if err != nil || f.IsKeepaliveReply() {
			continue
		}
		if !f.IsKeepalive() {
			last = f.Seq
		} else if len(f.Payload) == 9 {
			notices++
			if next := binary.BigEndian.Uint64(f.Payload[1:]); f.Payload[0] != 0 || next <= last {
				t.Fatalf("payload %x after packet %d", f.Payload, last)
			}
		}
	}
	if notices != restNotices {
		t.Fatalf("%d notices, want %d", notices, restNotices)
	}
	// The silent leg is told the same with every question, and at the end that it
	// is in use again, also in a call where nobody speaks.
	var asked, rested int
	ordinary := false
	for len(first.any) > 0 {
		f, err := Unpack(<-first.any)
		if err != nil || !f.IsKeepalive() || f.IsKeepaliveReply() {
			continue
		}
		asked++
		ordinary = len(f.Payload) != 9
		if !ordinary {
			rested++
		}
	}
	if rested == 0 || !ordinary {
		t.Fatalf("%d of %d questions said that the leg rests, the last one said so: %v", rested, asked, !ordinary)
	}
}

func TestAReactivatedTakeoverNeverTellsTheReserveToRest(t *testing.T) {
	tr, fars := stepped(t, 1)
	start := time.Now().Add(time.Second)
	step := func(after time.Duration, heard ...uint8) {
		at := start.Add(after)
		tr.linkMu.Lock()
		for _, id := range heard {
			tr.linkRX[id] = at
		}
		tr.linkMu.Unlock()
		tr.lastPayloadNano.Store(at.UnixNano())
		tr.takeoverStep(at)
	}

	// Primary leg 1 stalls -> reserve leg 2 takes over.
	step(0)
	step(600 * time.Millisecond)
	if tr.Stats.Takeovers.Load() != 1 {
		t.Fatalf("takeovers = %d, want 1", tr.Stats.Takeovers.Load())
	}

	// Primary leg 1 answers steadily for 1s -> takeover 1 ends and queues 3 restNotices for leg 2.
	for at := 700 * time.Millisecond; at <= 1800*time.Millisecond; at += 100 * time.Millisecond {
		step(at, 1, 2)
	}
	tr.linkMu.RLock()
	activeAfterReturn := tr.takeover.active
	noticesLeft := tr.takeover.notices[2]
	tr.linkMu.RUnlock()
	if activeAfterReturn || noticesLeft == 0 {
		t.Fatalf("after return: active=%v notices=%d, want false and >0", activeAfterReturn, noticesLeft)
	}

	// Clear frames sent so far on reserve leg 2, then primary leg 1 fails immediately
	// (e.g. send error / interface bounce) while restNotices are still pending.
	time.Sleep(30 * time.Millisecond)
	for len(fars[1].any) > 0 {
		<-fars[1].any
	}
	tr.SetLinkHealth(1, false)
	step(1850 * time.Millisecond)

	if tr.Stats.Takeovers.Load() != 2 {
		t.Fatalf("takeovers = %d, want 2", tr.Stats.Takeovers.Load())
	}
	tr.linkMu.RLock()
	carrying := tr.scheduler.carryingPaths(nil)
	tr.linkMu.RUnlock()
	if !slices.Equal(carrying, []uint8{2}) {
		t.Fatalf("carrying = %v, want [2]", carrying)
	}

	time.Sleep(50 * time.Millisecond)
	for len(fars[1].any) > 0 {
		f, err := Unpack(<-fars[1].any)
		if err != nil {
			continue
		}
		if f.IsKeepalive() && !f.IsKeepaliveReply() && len(f.Payload) == 9 {
			t.Fatalf("sent 9-byte rest notice (%x) on reserve leg 2 on the tick takeover re-activated", f.Payload)
		}
	}
}

func TestALegNotMeasuredYetDoesNotShortenTheWaitForASlowOne(t *testing.T) {
	tr, _ := stepped(t, 2)
	tr.linkMu.Lock()
	// Four round trips are 800 ms, more than the usual half second.
	tr.smoothRTT[1] = 200 * time.Millisecond
	tr.linkMu.Unlock()

	start := time.Now().Add(time.Second)
	for _, step := range []struct {
		after time.Duration
		want  uint64
	}{{0, 0}, {600 * time.Millisecond, 0}, {810 * time.Millisecond, 1}} {
		at := start.Add(step.after)
		tr.lastPayloadNano.Store(at.UnixNano())
		tr.takeoverStep(at)
		if got := tr.Stats.Takeovers.Load(); got != step.want {
			t.Fatalf("after %v: takeovers = %d, want %d", step.after, got, step.want)
		}
	}
}
