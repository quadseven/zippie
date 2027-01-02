//go:build linux && !386

package zippie

import (
	"encoding/binary"
	"errors"
	"net"
	"sync"
	"syscall"
	"testing"
	"time"
)

// bench is two WireGuards, one at each end, with up to two pairs of engines between them
// on the same ports.
type bench struct {
	t          *testing.T
	near, far  *net.UDPConn // the WireGuard of the router, and of home
	routerPort *net.UDPAddr
	homePort   *net.UDPAddr

	mu    sync.Mutex
	from  map[int]map[uint32]time.Time // port of the home engine -> packet -> arrival
	heard map[uint32]time.Time         // packets of home that reached the router's WireGuard

	atStart map[*Transport]uint64
}

func listen(t *testing.T) *net.UDPConn {
	t.Helper()
	c, err := net.ListenUDP("udp4", &net.UDPAddr{IP: net.IPv4(127, 0, 0, 1)})
	if err != nil {
		t.Fatal(err)
	}
	SizeSocketBuffers(c, "a test's WireGuard")
	t.Cleanup(func() { c.Close() })
	return c
}

// newBench starts nothing yet. Home's WireGuard sends every packet back to whoever
// delivered it, which is what roaming comes to.
func newBench(t *testing.T) *bench {
	b := &bench{
		t: t, near: listen(t), far: listen(t),
		from: map[int]map[uint32]time.Time{}, heard: map[uint32]time.Time{},
		atStart: map[*Transport]uint64{},
	}
	free := func() *net.UDPAddr {
		c := listen(t)
		defer c.Close()
		return c.LocalAddr().(*net.UDPAddr)
	}
	b.routerPort, b.homePort = free(), free()
	go func() {
		buf := make([]byte, 2048)
		for {
			n, src, err := b.far.ReadFromUDP(buf)
			if err != nil {
				return
			}
			b.mu.Lock()
			if b.from[src.Port] == nil {
				b.from[src.Port] = map[uint32]time.Time{}
			}
			b.from[src.Port][binary.BigEndian.Uint32(buf)] = time.Now()
			b.mu.Unlock()
			_, _ = b.far.WriteToUDP(buf[:n], src)
		}
	}()
	go func() {
		buf := make([]byte, 2048)
		for {
			if _, err := b.near.Read(buf); err != nil {
				return
			}
			b.mu.Lock()
			b.heard[binary.BigEndian.Uint32(buf)] = time.Now()
			b.mu.Unlock()
		}
	}()
	return b
}

// pair starts an engine at each end. The first pair is alone, a later one joins.
func (b *bench) pair(join Colour, legs []LinkSpec) (router, home *Transport) {
	b.t.Helper()
	home, err := NewHome(HomeConfig{
		Listen: b.homePort, Local: &net.UDPAddr{IP: net.IPv4(127, 0, 0, 1)},
		WGServer: b.far.LocalAddr().(*net.UDPAddr), ReorderDeadline: 50 * time.Millisecond, Join: join,
	})
	if err != nil {
		b.t.Fatalf("home: %v", err)
	}
	router, err = NewTravel(TravelConfig{Local: b.routerPort, ReorderDeadline: 50 * time.Millisecond, Join: join})
	if err != nil {
		b.t.Fatalf("router: %v", err)
	}
	for _, tr := range []*Transport{home, router} {
		tr.Start()
		b.t.Cleanup(tr.Close)
	}
	res, err := router.SyncLinks(legs)
	if err != nil || len(res.Failed) != 0 {
		b.t.Fatalf("legs: %+v, %v", res, err)
	}
	time.Sleep(50 * time.Millisecond) // what the kernel handed over at the start is read by now
	b.atStart[router], b.atStart[home] = strangers(router), strangers(home)
	router.SendKeepalives()
	return router, home
}

// wrong counts frames of the other colour since the joiner's filters are on. The few
// microseconds before that are the kernel's, and a frame there is refused.
func (b *bench) wrong(tr *Transport) uint64 { return strangers(tr) - b.atStart[tr] }

func (b *bench) legs() []LinkSpec {
	leg := LinkSpec{PathID: 1, Name: "a", Remote: b.homePort.String(), Weight: 100, Healthy: true}
	other := leg
	other.PathID, other.Name = 2, "b"
	return []LinkSpec{leg, other}
}

// send gives the router's engines n packets, some 4000 a second, numbered from first.
func (b *bench) send(first, n int, during func(i int)) {
	b.t.Helper()
	packet := make([]byte, 400)
	for i := 0; i < n; i++ {
		if during != nil {
			during(i)
		}
		binary.BigEndian.PutUint32(packet, uint32(first+i))
		if _, err := b.near.WriteToUDP(packet, b.routerPort); err != nil {
			b.t.Fatal(err)
		}
		if i%4 == 3 {
			time.Sleep(time.Millisecond)
		}
	}
	time.Sleep(150 * time.Millisecond)
}

// arrived counts packets first to first+n that one home engine delivered.
func (b *bench) arrived(home *Transport, first, n int) int {
	b.mu.Lock()
	defer b.mu.Unlock()
	count := 0
	for i := range b.from[home.LocalAddr().Port] {
		if int(i) >= first && int(i) < first+n {
			count++
		}
	}
	return count
}

func (b *bench) answered(first, n int) int {
	b.mu.Lock()
	defer b.mu.Unlock()
	count := 0
	for i := range b.heard {
		if int(i) >= first && int(i) < first+n {
			count++
		}
	}
	return count
}

func strangers(tr *Transport) uint64 { return tr.Stats.Unauthenticated.Load() }

func TestTwoPairsShareEveryPortAndHearOnlyTheirOwnColour(t *testing.T) {
	b := newBench(t)
	router, home := b.pair(Alone, b.legs())
	b.send(0, 400, nil)
	if got := b.arrived(home, 0, 400); got != 400 {
		t.Fatalf("the first pair alone delivered %d of 400", got)
	}
	newRouter, newHome := b.pair(JoinOdd, router.LinkSpecs())

	const n = 4000
	next := 1000
	for _, share := range []int{0, 10, 100, 0} {
		if err := newRouter.SetShare(share); err != nil {
			t.Fatal(err)
		}
		b.send(next, n, nil)
		old, joined := b.arrived(home, next, n), b.arrived(newHome, next, n)
		if old+joined < n-4 {
			t.Errorf("share %d: %d and %d arrived of %d", share, old, joined, n)
		}
		// The ticket's bound: two points. One standard deviation of 4000 draws at a
		// tenth is half a point.
		if want := n * share / 100; joined < want-n/50 || joined > want+n/50 {
			t.Errorf("share %d: the joiner had %d of %d", share, joined, n)
		}
		if back := b.answered(next, n); back < n-4 {
			t.Errorf("share %d: %d of %d came back", share, back, n)
		}
		next += n
	}
	for name, tr := range map[string]*Transport{
		"router": router, "home": home, "new router": newRouter, "new home": newHome,
	} {
		if got := b.wrong(tr); got != 0 {
			t.Errorf("%s was handed %d frames of the other colour", name, got)
		}
	}
}

func TestTheEndOfTheJoinerGivesEverythingBack(t *testing.T) {
	b := newBench(t)
	router, home := b.pair(Alone, b.legs())
	newRouter, _ := b.pair(JoinOdd, router.LinkSpecs())
	if err := newRouter.SetShare(100); err != nil {
		t.Fatal(err)
	}
	const n = 4000
	b.send(0, n, func(i int) {
		if i == n/2 {
			go newRouter.Close()
		}
	})
	b.mu.Lock()
	defer b.mu.Unlock()
	var longest time.Duration
	last := time.Time{}
	for i := uint32(0); i < n; i++ {
		if at, ok := b.heard[i]; ok {
			if gap := at.Sub(last); !last.IsZero() && gap > longest {
				longest = gap
			}
			last = at
		}
	}
	// The ticket's bound.
	if longest >= 100*time.Millisecond {
		t.Errorf("nothing came back for %v", longest)
	}
	if got := len(b.from[home.LocalAddr().Port]); got < n/2-200 {
		t.Errorf("the first pair took over %d packets of about %d", got, n/2)
	}
}

// Between its bind and its filter a joiner can be handed a frame of the other version.
// It must not follow that one, or it refuses every frame of its own far end.
func TestAJoinerNeverFollowsTheOtherColour(t *testing.T) {
	joiner := &Transport{cfg: Config{Join: JoinOdd}, reassembler: NewReassembler(time.Second)}
	for _, step := range []struct {
		epoch uint32
		taken bool
	}{{epoch: 8}, {epoch: 9, taken: true}, {epoch: 8}, {epoch: 9, taken: true}} {
		frame := Frame{Epoch: step.epoch, Payload: []byte("x")}
		if got := joiner.acceptEpochLocked(frame, nil, nil); got != step.taken {
			t.Fatalf("epoch %d: taken %v", step.epoch, got)
		}
	}
	alone := &Transport{reassembler: NewReassembler(time.Second)}
	if !alone.acceptEpochLocked(Frame{Epoch: 9, Payload: []byte("x")}, nil, nil) {
		t.Error("an engine that joined nobody refused a far end by its colour")
	}
}

// The odd home end goes one day, and an ordinary one is always even.
func TestAnEngineThatStandsAloneFollowsAnOrdinaryHomeEnd(t *testing.T) {
	tr := &Transport{cfg: Config{Join: JoinOdd}, reassembler: NewReassembler(time.Second)}
	tr.StandAlone()
	if !tr.acceptEpochLocked(Frame{Epoch: 8, Payload: []byte("x")}, nil, nil) {
		t.Fatal("deaf to an even home end")
	}
}

func TestTheNextJoinerTakesTheOtherColourAfterThePromotion(t *testing.T) {
	b := newBench(t)
	first, firstHome := b.pair(Alone, b.legs())
	second, secondHome := b.pair(JoinOdd, first.LinkSpecs())
	if err := second.SetShare(100); err != nil {
		t.Fatal(err)
	}
	first.Close()
	firstHome.Close()
	b.send(0, 400, nil)
	if got := b.arrived(secondHome, 0, 400); got < 398 {
		t.Fatalf("the promoted pair delivered %d of 400", got)
	}

	third, thirdHome := b.pair(JoinEven, second.LinkSpecs())
	b.send(1000, 400, nil)
	if got := b.arrived(secondHome, 1000, 400); got < 398 {
		t.Errorf("without a share for the third, the second delivered %d of 400", got)
	}
	if err := third.SetShare(100); err != nil {
		t.Fatal(err)
	}
	b.send(2000, 400, nil)
	if got := b.arrived(thirdHome, 2000, 400); got < 398 {
		t.Errorf("the third delivered %d of 400", got)
	}
	for name, tr := range map[string]*Transport{"second": second, "third": third, "its home": thirdHome} {
		if got := b.wrong(tr); got != 0 {
			t.Errorf("%s was handed %d frames of the other colour", name, got)
		}
	}
}

func TestAKernelWithoutTheFilterRefusesTheJoinerAndLeavesTheFirst(t *testing.T) {
	b := newBench(t)
	router, home := b.pair(Alone, b.legs())
	real := attachFilterFdFn
	attachFilterFdFn = func(int, []filterOp) error { return syscall.ENOPROTOOPT }
	defer func() { attachFilterFdFn = real }()
	joiner, err := NewTravel(TravelConfig{Local: b.routerPort, Join: JoinOdd})
	if err == nil {
		joiner.Close()
	}
	if !errors.Is(err, syscall.ENOPROTOOPT) {
		t.Fatalf("the joiner started: %v", err)
	}
	b.send(0, 400, nil)
	if got := b.arrived(home, 0, 400); got != 400 {
		t.Errorf("the first pair delivered %d of 400 after the refusal", got)
	}
	if len(router.LinkSpecs()) != 2 {
		t.Error("the first engine lost a leg")
	}
}

func TestAJoinerNeedsThePortOfEachLegAndTheOtherNeedsNoShare(t *testing.T) {
	b := newBench(t)
	router, _ := b.pair(Alone, b.legs())
	if err := router.SetShare(50); !errors.Is(err, ErrNotJoined) {
		t.Errorf("an engine that joined nobody took a share: %v", err)
	}
	joiner, err := NewTravel(TravelConfig{Local: b.routerPort, Join: JoinOdd})
	if err != nil {
		t.Fatal(err)
	}
	defer joiner.Close()
	for _, share := range []int{-1, 101} {
		if joiner.SetShare(share) == nil {
			t.Errorf("a share of %d was taken", share)
		}
	}
	res, err := joiner.SyncLinks(b.legs())
	if err != nil || len(res.Failed) != 2 {
		t.Errorf("legs without a port of the other engine: %+v, %v", res, err)
	}
}
