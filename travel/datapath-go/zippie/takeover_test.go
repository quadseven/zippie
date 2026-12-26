package zippie

import (
	"net"
	"slices"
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
			if mute {
				continue
			}
			f.any <- slices.Clone(buf[:n])
			frame, err := Unpack(buf[:n])
			if err != nil {
				continue
			}
			if !frame.IsKeepalive() {
				f.data <- time.Now()
				continue
			}
			if len(frame.Payload) == 1 {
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
	go tr.Run()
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
