package zippie

import (
	"bytes"
	"encoding/binary"
	"fmt"
	"net"
	"testing"
	"time"
)

// End-to-end datapath throughput over loopback: a travel-role transport and a
// home-role transport wired together, exactly as they sit either side of a
// real tunnel, with the physical link replaced by loopback so the measurement
// is the DATAPATH and not the cellular modem.
//
// This is the number the whole port exists to move. The Python equivalent
// lives in tools/loopback_throughput.py so the two can be run back to back on
// the same router and compared without arguing about methodology.

func loopbackPair(t testing.TB, payloadSize int) (send *net.UDPConn, sink *net.UDPConn,
	travel *Transport, home *Transport, cleanup func()) {

	// A socket standing in for the real wg server at the home end: whatever
	// the home transport delivers lands here.
	sinkConn, err := net.ListenUDP("udp4", &net.UDPAddr{IP: net.IPv4(127, 0, 0, 1)})
	if err != nil {
		t.Fatalf("sink: %v", err)
	}
	sinkAddr := sinkConn.LocalAddr().(*net.UDPAddr)

	homeListen := &net.UDPAddr{IP: net.IPv4(127, 0, 0, 1), Port: 0}
	homeLocal := &net.UDPAddr{IP: net.IPv4(127, 0, 0, 1), Port: 0}

	h, err := New(Config{
		LocalBind: homeLocal, ReorderDeadline: 250 * time.Millisecond,
		Roam: true, WGPeer: sinkAddr, Classifier: DefaultClassifierConfig(), Epoch: 42,
	})
	if err != nil {
		t.Fatalf("home: %v", err)
	}
	// Bind the home link explicitly so we can learn the port it landed on.
	hl, err := net.ListenUDP("udp4", homeListen)
	if err != nil {
		t.Fatalf("home link: %v", err)
	}
	homeAddr := hl.LocalAddr().(*net.UDPAddr)
	hl.Close()
	if err := h.AddLink(LinkEndpoint{
		PathID: 0, Name: "wan", Remote: homeAddr, Weight: 100, Listen: homeAddr,
	}); err != nil {
		t.Fatalf("home link: %v", err)
	}

	tr, err := New(Config{
		LocalBind:       &net.UDPAddr{IP: net.IPv4(127, 0, 0, 1), Port: 0},
		ReorderDeadline: 250 * time.Millisecond,
		Classifier:      ClassifierConfig{DuplicateEnabled: false}, Epoch: 42,
	})
	if err != nil {
		t.Fatalf("travel: %v", err)
	}
	if err := tr.AddLink(LinkEndpoint{
		PathID: 0, Name: "leg0", Remote: homeAddr, Weight: 100,
	}); err != nil {
		t.Fatalf("travel link: %v", err)
	}

	go tr.Run()
	go h.Run()
	time.Sleep(50 * time.Millisecond)

	// The socket that plays the part of local WireGuard handing us datagrams.
	src, err := net.DialUDP("udp4", nil, tr.local.LocalAddr().(*net.UDPAddr))
	if err != nil {
		t.Fatalf("src: %v", err)
	}
	return src, sinkConn, tr, h, func() {
		src.Close()
		tr.Close()
		h.Close()
		sinkConn.Close()
	}
}

func runThroughput(t testing.TB, packets, payloadSize int) (float64, int) {
	src, sink, _, _, cleanup := loopbackPair(t, payloadSize)
	defer cleanup()

	// Loopback UDP drops under a tight write loop, and harder on a 256 MB
	// router than on a laptop. That is the harness overrunning the socket, not
	// the datapath failing, so give both ends room and measure what actually
	// arrived rather than demanding every packet.
	_ = src.SetWriteBuffer(4 << 20)
	_ = sink.SetReadBuffer(4 << 20)

	payload := make([]byte, payloadSize)
	got := make(chan int, 1)
	go func() {
		buf := make([]byte, 65535)
		n := 0
		for {
			// Stop when the far end has been quiet for a beat, rather than
			// waiting for a count that loss makes unreachable.
			_ = sink.SetReadDeadline(time.Now().Add(400 * time.Millisecond))
			if _, _, err := sink.ReadFromUDP(buf); err != nil {
				break
			}
			n++
		}
		got <- n
	}()

	start := time.Now()
	for i := 0; i < packets; i++ {
		if _, err := src.Write(payload); err != nil {
			break
		}
		// A brief yield every so often keeps the socket from overrunning on
		// slow hardware without meaningfully pacing the measurement.
		if i%64 == 63 {
			time.Sleep(time.Millisecond)
		}
	}
	sendElapsed := time.Since(start)
	received := <-got
	mbits := float64(received) * float64(payloadSize) * 8 / sendElapsed.Seconds() / 1e6
	return mbits, received
}

// runPacedLoopback checks correctness without mistaking a saturated local
// UDP receive queue for a datapath loss. The separate benchmark deliberately
// retains the burst workload for throughput measurement.
func runPacedLoopback(t *testing.T, src, sink *net.UDPConn, travel, home *Transport, packets, payloadSize int) {
	t.Helper()
	want := make([]byte, payloadSize)
	got := make([]byte, payloadSize+1)
	deadline := time.Now().Add(30 * time.Second)
	if err := sink.SetReadDeadline(deadline); err != nil {
		t.Fatalf("sink deadline: %v", err)
	}
	if err := src.SetWriteDeadline(deadline); err != nil {
		t.Fatalf("source deadline: %v", err)
	}
	for i := 0; i < packets; i++ {
		binary.BigEndian.PutUint32(want[:4], uint32(i))
		if _, err := src.Write(want); err != nil {
			t.Fatalf("write payload %d: %v", i, err)
		}
		n, _, err := sink.ReadFromUDP(got)
		if err != nil {
			t.Fatalf("payload %d/%d: %v; travel=%v home=%v", i, packets, err, travel.StatsSnapshot(), home.StatsSnapshot())
		}
		if !bytes.Equal(got[:n], want) {
			t.Fatalf("payload %d/%d changed or arrived out of order", i, packets)
		}
	}
}

func TestLoopbackDatapathCarriesEndToEnd(t *testing.T) {
	t.Parallel()
	// All distinct payloads must survive framing, scheduling, reassembly and
	// local delivery. Saturation is measured by BenchmarkEndToEnd separately.
	src, sink, travel, home, cleanup := loopbackPair(t, 1263)
	defer cleanup()
	runPacedLoopback(t, src, sink, travel, home, 500, 1263)
}

// BenchmarkEndToEnd reports the figure to compare against the Python
// implementation. Run with -benchtime=1x since each iteration is a full run.
func BenchmarkEndToEnd(b *testing.B) {
	for _, size := range []int{1263} {
		b.Run(fmt.Sprintf("payload-%d", size), func(b *testing.B) {
			for i := 0; i < b.N; i++ {
				mbits, received := runThroughput(b, 20000, size)
				b.ReportMetric(mbits, "Mbit/s")
				b.ReportMetric(float64(received), "delivered")
			}
		})
	}
}

func TestPacedLoopbackSurvivesSlowTravelReader(t *testing.T) {
	t.Parallel()
	src, sink, travel, home, cleanup := loopbackPair(t, 1263)
	defer cleanup()
	// Small, but larger than one framed 1263-byte payload. Linux doubles the
	// value and enforces a floor, so 1024 still held a datagram there; macOS
	// takes 1024 as the hard limit and drops every datagram, which made this
	// test fail on every macOS run (#423).
	if err := travel.local.SetReadBuffer(4096); err != nil {
		t.Fatalf("travel receive buffer: %v", err)
	}
	travel.linkMu.Lock()
	unlocked := make(chan struct{})
	defer func() { <-unlocked }()
	go func() {
		time.Sleep(100 * time.Millisecond)
		travel.linkMu.Unlock()
		close(unlocked)
	}()
	runPacedLoopback(t, src, sink, travel, home, 500, 1263)
}

// BenchmarkBidirectionalSealedFEC2Links measures bidirectional two-link traffic
// with AuthRequire, AES-256-GCM sealing, and FEC enabled so mutex contention
// can be profiled directly with -mutexprofile.
func BenchmarkBidirectionalSealedFEC2Links(b *testing.B) {
	ident := testSealedIdentity(b, 42)

	homeWG, err := net.ListenUDP("udp4", &net.UDPAddr{IP: net.IPv4(127, 0, 0, 1), Port: 0})
	if err != nil {
		b.Fatalf("homeWG: %v", err)
	}
	defer homeWG.Close()
	_ = homeWG.SetReadBuffer(4 << 20)
	_ = homeWG.SetWriteBuffer(4 << 20)

	travelWG, err := net.ListenUDP("udp4", &net.UDPAddr{IP: net.IPv4(127, 0, 0, 1), Port: 0})
	if err != nil {
		b.Fatalf("travelWG: %v", err)
	}
	defer travelWG.Close()
	_ = travelWG.SetReadBuffer(4 << 20)
	_ = travelWG.SetWriteBuffer(4 << 20)

	homeAddr0 := freeUDPAddr(b)
	homeAddr1 := freeUDPAddr(b)

	home, err := New(Config{
		Identity:        ident,
		Auth:            AuthRequire,
		LocalBind:       &net.UDPAddr{IP: net.IPv4(127, 0, 0, 1), Port: 0},
		ReorderDeadline: 250 * time.Millisecond,
		Roam:            true,
		WGPeer:          homeWG.LocalAddr().(*net.UDPAddr),
		Classifier:      ClassifierConfig{DuplicateEnabled: false},
		Epoch:           101,
		FEC:             FECConfig{GroupSize: 4},
	})
	if err != nil {
		b.Fatalf("home New: %v", err)
	}
	for id, addr := range []*net.UDPAddr{homeAddr0, homeAddr1} {
		if err := home.AddLink(LinkEndpoint{
			PathID: uint8(id), Name: fmt.Sprintf("wan%d", id), Remote: addr, Weight: 100, Listen: addr,
		}); err != nil {
			b.Fatalf("home AddLink %d: %v", id, err)
		}
	}

	travel, err := New(Config{
		Identity:        ident,
		Auth:            AuthRequire,
		LocalBind:       &net.UDPAddr{IP: net.IPv4(127, 0, 0, 1), Port: 0},
		ReorderDeadline: 250 * time.Millisecond,
		WGPeer:          travelWG.LocalAddr().(*net.UDPAddr),
		Classifier:      ClassifierConfig{DuplicateEnabled: false},
		Epoch:           202,
		FEC:             FECConfig{GroupSize: 4},
	})
	if err != nil {
		b.Fatalf("travel New: %v", err)
	}
	for id, addr := range []*net.UDPAddr{homeAddr0, homeAddr1} {
		if err := travel.AddLink(LinkEndpoint{
			PathID: uint8(id), Name: fmt.Sprintf("leg%d", id), Remote: addr, Weight: 100,
		}); err != nil {
			b.Fatalf("travel AddLink %d: %v", id, err)
		}
	}

	go travel.Run()
	go home.Run()
	defer func() {
		travel.Close()
		home.Close()
	}()

	// Prime roaming on both home links.
	travel.SendKeepalives()
	deadline := time.Now().Add(2 * time.Second)
	for time.Now().Before(deadline) {
		home.linkMu.RLock()
		ready := home.links[0].remote.Load() != nil && home.links[1].remote.Load() != nil
		home.linkMu.RUnlock()
		if ready {
			break
		}
		time.Sleep(5 * time.Millisecond)
	}

	stop := make(chan struct{})
	drainDone := make(chan struct{}, 2)
	drain := func(c *net.UDPConn) {
		buf := make([]byte, 4096)
		for {
			_ = c.SetReadDeadline(time.Now().Add(50 * time.Millisecond))
			_, _, _ = c.ReadFromUDP(buf)
			select {
			case <-stop:
				drainDone <- struct{}{}
				return
			default:
			}
		}
	}
	go drain(homeWG)
	go drain(travelWG)

	payload := bytes.Repeat([]byte{0xab}, 1200)
	travelLocal := travel.LocalAddr()
	homeLocal := home.LocalAddr()
	const packetsPerDir = 10000

	b.ResetTimer()
	for i := 0; i < b.N; i++ {
		done := make(chan struct{}, 2)
		sendLoop := func(c *net.UDPConn, dst *net.UDPAddr) {
			for p := 0; p < packetsPerDir; p++ {
				_, _ = c.WriteToUDP(payload, dst)
				if p%64 == 63 {
					time.Sleep(time.Millisecond)
				}
			}
			done <- struct{}{}
		}
		go sendLoop(travelWG, travelLocal)
		go sendLoop(homeWG, homeLocal)
		<-done
		<-done
	}
	b.StopTimer()

	close(stop)
	<-drainDone
	<-drainDone
}
