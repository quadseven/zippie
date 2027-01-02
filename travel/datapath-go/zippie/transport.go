package zippie

import (
	"cmp"
	"errors"
	"fmt"
	"log"
	"math"
	"net"
	"net/netip"
	"slices"
	"strconv"
	"sync"
	"sync/atomic"
	"syscall"
	"time"
)

// LinkEndpoint is one physical link: where it sends, and what it binds to.
// epochTakeoverIdle is how long a stream must be silent before a frame
// bearing a different epoch is allowed to replace it. Long enough that a real
// restart is never blocked in practice, short enough that a genuinely dead
// peer recovers quickly.
const epochTakeoverIdle = 5 * time.Second

// NackMaxDelayFraction bounds how long a gap may be held waiting for a leg to
// prove it moved past it, as a fraction of the reorder deadline (#108).
//
// DERIVED, NOT A SECOND CONSTANT, mirroring Python's NACK_MAX_DELAY_FRACTION
// (transport.py). The point of waiting is to be ANSWERED, and the answer has
// to arrive before the reassembler gives up on the gap - past that the
// retransmit is a frame bought for nothing. 0.6 leaves 40% of the deadline for
// the NACK to travel, be answered, and come back on a different leg.
const NackMaxDelayFraction = 0.6

// nackCeiling is the longest a gap may wait for leg evidence under deadline.
func nackCeiling(deadline time.Duration) time.Duration {
	return time.Duration(float64(deadline) * NackMaxDelayFraction)
}

// DefaultNackDelay is how long a gap is left to close on its own before it is
// asked for. Shared with the client home (clients.go), so a phone's stream is
// judged by the same clock as the travel router's.
const DefaultNackDelay = 60 * time.Millisecond

// TickInterval is how often a receiver releases gaps that have outlived the
// reorder deadline and sends the NACKs that have come due. The client home's
// caller ticks at the same rate (ClientHome.Tick).
const TickInterval = 20 * time.Millisecond

type LinkEndpoint struct {
	PathID uint8
	Name   string
	// Device is the SO_BINDTODEVICE target, e.g. "apclix0". Without it the
	// kernel picks a source interface from its own routing table and every
	// "path" leaves via whichever link currently wins the default route - N
	// sockets, one actual path. This is what makes a bond a bond.
	Device string
	// Pin takes the place of Device where the system has no interface names to
	// give: Android pins a socket to a network handle, and only the app can. It
	// runs once, on the fresh socket. An error means there is no leg.
	Pin    func(fd int) error
	Remote *net.UDPAddr
	Weight int
	// MaxKbps is a DELIBERATE ceiling, and is not the same as a low weight.
	// Weight decides this link's SHARE of traffic, so a small weight on a busy
	// bond still moves real volume - and on a 5 GB plan, a small share of a lot
	// is the whole month. Zero means uncapped. See ratelimit.go.
	MaxKbps int
	// Reserve is a leg that waits, open and silent, for a takeover (takeover.go).
	Reserve bool
	// Listen is set on the HOME side only. The travel side dials out on
	// ephemeral source ports; home must listen on a known port because the
	// travel router cannot know an ephemeral one.
	Listen *net.UDPAddr
	// JoinPort is the port of this leg in the engine this one joins (colour.go).
	JoinPort int
}

type TransportStats struct {
	// Client bytes inside the tunnel, estimated by clientBytes.
	ClientTX, ClientRX atomic.Uint64
	Sent               atomic.Uint64
	Received           atomic.Uint64
	SendErrors         atomic.Uint64
	// RateLimited counts frames a deliberate per-link cap turned away. A
	// capped link refusing everything looks identical to one nobody scheduled
	// onto, so it is counted separately from a send error.
	RateLimited   atomic.Uint64
	// LocalRefused counts packets from a local socket that is not the tunnel.
	LocalRefused atomic.Uint64
	Malformed     atomic.Uint64
	NacksReceived atomic.Uint64
	NoPath        atomic.Uint64
	// Frames whose epoch did not match a live stream: spoofed, stale, or a
	// restart that arrived while the real peer was still talking.
	Unauthenticated atomic.Uint64

	// The three header-MAC counters (auth.go). They are what a rollout is
	// WATCHED with, and they only ever move above auth level off:
	//
	//   MACVerified - arrived as v3 and the MAC checked out
	//   MACLegacy   - arrived as v2 and was accepted because the rung still
	//                 tolerates legacy. This going to zero is the signal that
	//                 the far end has finished moving to sign, and therefore
	//                 that require is safe.
	//   MACRejected - dropped for failing to authenticate. Counted apart from
	//                 Malformed so a forgery attempt is not filed as a bad
	//                 datagram, and so the two can be alerted on differently.
	MACVerified atomic.Uint64
	MACLegacy   atomic.Uint64
	MACRejected atomic.Uint64

	// Packets lost inside this machine, which every counter above reads as loss
	// on the link (#750). SendBufferFull is also in SendErrors.
	SendBufferFull atomic.Uint64
	// Takeovers counts how often a reserve stepped in (takeover.go).
	Takeovers atomic.Uint64
	// SentFirst counts packets of the named devices that went first (first.go).
	SentFirst       atomic.Uint64
	LocalSendErrors atomic.Uint64
}

type link struct {
	ep   LinkEndpoint
	conn *net.UDPConn
	out  legWriter
	// Reply target, mutated by roaming. Atomic so readLink and sendOn do not
	// contend on linkMu.
	remote atomic.Pointer[net.UDPAddr]
	// lastRemote mirrors remote in value form for readLink so steady-state
	// packets from an unchanged peer avoid *net.UDPAddr allocations. Owned
	// exclusively by readLink after AddLink initializes it.
	lastRemote netip.AddrPort
	// limiter is nil for an uncapped link, which is most of them. A nil
	// *RateLimiter allows everything, so the send path needs no branch.
	limiter atomic.Pointer[RateLimiter]
	// lastRXNano tracks the last linkRX update timestamp (UnixNano) so
	// creditLink can avoid taking linkMu.Lock on every steady-state packet.
	lastRXNano atomic.Int64
	reserve    atomic.Bool
	// rec is the leg's durable record, reached from the hot path without a map.
	rec atomic.Pointer[legRecord]
}

func normalizeAddrPort(ap netip.AddrPort) netip.AddrPort {
	if !ap.IsValid() {
		return netip.AddrPort{}
	}
	return netip.AddrPortFrom(ap.Addr().Unmap(), ap.Port())
}

func udpAddrToAddrPort(a *net.UDPAddr) netip.AddrPort {
	if a == nil || a.Port < 0 || a.Port > 65535 {
		return netip.AddrPort{}
	}
	return normalizeAddrPort(a.AddrPort())
}

func (l *link) maybeRoam(addr netip.AddrPort) {
	norm := normalizeAddrPort(addr)
	if !norm.IsValid() || norm == l.lastRemote {
		return
	}
	l.lastRemote = norm
	l.remote.Store(net.UDPAddrFromAddrPort(norm))
}

// Config carries the knobs that differ between the travel and home roles.
type Config struct {
	// Identity makes this a wire-v3 endpoint. Nil keeps v2, which is what the
	// router speaking to the Python home requires - see TravelConfig.Identity.
	Identity *Identity
	// Auth is the rung this endpoint stands on in the header-MAC rollout
	// (auth.go). THE ZERO VALUE IS OFF and is byte-for-byte what this
	// transport did before the MAC existed.
	//
	// Auth and Identity are set together or not at all; New refuses either one
	// alone. A key with no rung would be a credential nobody uses, and a rung
	// with no key would be a policy nothing can enforce - both are the kind of
	// half-configuration that reads as protection and provides none.
	Auth AuthLevel
	// LocalBind is the loopback socket WireGuard is pointed at.
	LocalBind       *net.UDPAddr
	ReorderDeadline time.Duration
	NackDelay       time.Duration
	// Roam makes a link's reply target follow the source of each received
	// frame. Home needs it - it hears the travel router across whichever ISP
	// delivered last, and that is what makes per-packet failover work with
	// zero routing churn. Travel must NOT roam: it dials fixed remotes and
	// would otherwise follow a spoofed source.
	Roam bool
	// WGPeer must be PRESET on the home side. The real wg server never speaks
	// until it receives a handshake, and the transport cannot deliver that
	// handshake without already knowing where the server is - a deadlock the
	// loopback test surfaced. Travel learns it from the client's first packet.
	WGPeer     *net.UDPAddr
	Classifier ClassifierConfig
	Epoch      uint32
	// FEC is proactive XOR redundancy (fec.go). The ZERO VALUE IS OFF, and with
	// it off this transport puts exactly the bytes on the wire it did before FEC
	// existed - which is what lets a Go end keep talking to the Python home end.
	// Both ends must be Go AND configured before it does anything.
	FEC FECConfig
	// AdaptiveRecovery lets the reorder deadline widen under loss and leg skew,
	// up to MaxReorderDeadline, or a derived ceiling when that is zero. Off by
	// default: a phone keeps the fixed deadline it has always had.
	AdaptiveRecovery   bool
	MaxReorderDeadline time.Duration
	// DuplicateFanout is how many legs a duplicated packet goes on; anything
	// below two means two (D4). DuplicateLossPct widens that to every carrying
	// leg while all of them lose more than this share of their probes, and zero
	// turns the widening off.
	DuplicateFanout  int
	DuplicateLossPct float64
	// OvertakeMaxBytes is the largest packet handed up without waiting for older
	// ones (Reassembler.overtakeMaxBytes). Zero holds every packet.
	OvertakeMaxBytes int
	// DeliverAtOnceOnOneLeg hands every packet up as it arrives while exactly
	// one leg carries, instead of holding packets behind a gap (#648). The ZERO
	// VALUE IS OFF, and it is a travel-role setting: the home role refuses it,
	// because it listens on one socket and cannot tell how many legs the far
	// end has. The tunnel inside takes packets out of order while this is on.
	DeliverAtOnceOnOneLeg bool
	// TakeoverAfter is how long nothing may come back before a reserve leg
	// carries. Zero never does (takeover.go).
	TakeoverAfter time.Duration
	// FirstMaxKbps is how much of what WireGuard marks as first may go first
	// (first.go). Zero ignores the mark.
	FirstMaxKbps int
	// Join opens every port beside the engine that already holds it (colour.go).
	Join Colour
}

// sharesTunnelSide says whether WireGuard's port is one that the other engine holds.
// Only on the router: there WireGuard has one fixed address to send to. At home each
// engine has a port of its own, and WireGuard answers the one that delivered last.
func (c Config) sharesTunnelSide() bool { return c.Join != Alone && !c.Roam }

// Transport owns the sockets and moves the packets.
//
// UNLIKE THE PYTHON VERSION, the two directions run concurrently. There, one
// thread served a select loop, so encrypting-side and decrypting-side work
// took turns and per-packet cost was strictly additive. Here each socket has
// its own reader goroutine and Go's netpoller does the waiting, so the send
// and receive halves overlap.
//
// State is partitioned into independent lock domains with a strict lock order:
// syncMu -> deliverMu -> rxMu -> linkMu -> retxMu. Crypto (Sealer.Seal,
// computeMAC), FEC encoding, rate limiting, and UDP socket I/O all execute
// outside every lock but deliverMu, which exists to order one socket's writes.
type Transport struct {
	cfg   Config
	alone atomic.Bool // see StandAlone
	Stats TransportStats

	identity *Identity
	auth     AuthLevel

	// syncMu serialises whole reconciles. SyncLinks reads the live link set,
	// releases linkMu, then mutates through AddLink/RemoveLink which each take
	// linkMu again - so linkMu alone does NOT make a reconcile atomic. Two
	// overlapping syncs (the agent reconnecting while its previous connection
	// is still being served) would double-dial or drop a leg. Always taken
	// first in the lock order.
	syncMu sync.Mutex

	// deliverMu keeps the reassembler's order on the way out. It is held from
	// the push that releases packets until they are written to WireGuard. With
	// one reader per leg, a packet released first was otherwise written after
	// the ones another leg released next, and TCP reads that as loss (#733).
	deliverMu sync.Mutex

	// rxMu guards receive-only state: reassembler, nacks, fecDec, and peer
	// epoch tracking. Never held across crypto or socket I/O.
	rxMu          sync.Mutex
	reassembler   *Reassembler
	nacks         *NackTracker
	fecDec        *FECDecoder
	peerEpoch     uint32
	havePeerEpoch bool
	// When a frame last passed the epoch check. A restart may only take over
	// once the current stream has been quiet for epochTakeoverIdle.
	lastGoodFrame time.Time
	recovery      *adaptiveRecovery // nil unless Config.AdaptiveRecovery
	// Reused scratch for the carrying-path scan behind setDeliverAtOnceLocked,
	// guarded by rxMu like the rest of the receive state.
	rxCarrying []uint8

	// linkMu guards link membership, scheduler state, and keepalive/RTT maps.
	linkMu sync.RWMutex
	links  map[uint8]*link
	// Receive drops of leg sockets that are closed, under linkMu. A leg that
	// flaps gets a new socket, whose own count starts at zero.
	closedLegDrops uint64
	scheduler      *Scheduler
	linkRX         map[uint8]time.Time
	linkRTT        map[uint8]time.Duration
	smoothRTT      map[uint8]time.Duration // for chooseQuickest
	// path -> probe id -> when it went out. Per PROBE, not per leg: a reply
	// has to be matched to the probe that caused it, or a DROPPED probe is
	// indistinguishable from a SLOW one and the leg reports one whole probe
	// interval of phantom latency (quadseven/zippie#107).
	kaSent  map[uint8]map[uint64]time.Time
	kaProbe uint64
	// legs holds each leg's durable record; peerRTT the round trips the far end
	// reports, by path. Both are bounded by the one-byte path id.
	legs             map[uint8]*legRecord
	peerRTT          map[uint8]peerReading
	duplicateSampled time.Time
	first            *firstLane // nil when no packet may go first
	takeover         takeover

	started        time.Time
	lastClientNano atomic.Int64
	// When readLocal last had a packet to send, for the takeover.
	lastPayloadNano atomic.Int64

	// retxMu guards the retransmit ring buffer.
	retxMu     sync.Mutex
	retransmit *RetransmitBuffer

	// Owned exclusively by readLocal; StatsSnapshot reads their exported
	// counters via atomics without blocking sends.
	classifier *Classifier
	// fecEnc and fecDec are BOTH nil unless FEC was configured, and every use
	// is guarded on that. Nil is the off switch: no counter to check on the hot
	// path, and no way for a half-configured transport to emit parity.
	fecEnc         *FECEncoder
	fecWire        []byte        // reused parity datagram buffer, owned by readLocal
	fecCarrying    []uint8       // reused scratch for carrying-path scan, owned by readLocal
	fecParitySent  atomic.Uint64 // mirrors fecEnc.Stats.ParitySent for lock-free stats
	fecGroupsReset atomic.Uint64 // mirrors fecEnc.Stats.GroupsReset for lock-free stats

	wgPeer atomic.Pointer[net.UDPAddr]
	// tunnelPeer, once set, is the only local socket served; see ServeOnly.
	tunnelPeer atomic.Pointer[net.UDPAddr]

	local   *net.UDPConn
	loopUS  atomic.Uint64 // rolling mean of processing time, microseconds x100
	wake    chan struct{} // 1-buffered wakeup signal for event-driven deadline timer
	stop    chan struct{}
	// startMu keeps Start and Close apart. Close waits for the group, and a
	// Start that added to it once Close had begun waiting would end the
	// program. Held alone: nothing else is taken under it.
	startMu sync.Mutex
	wg      sync.WaitGroup
	stopped atomic.Bool
}

func New(cfg Config) (*Transport, error) {
	// BEFORE the socket, so a rejected configuration does not leak one.
	if cfg.Identity != nil && cfg.Auth == AuthOff {
		return nil, errors.New("an auth key was configured with auth level off: " +
			"set Auth to observe, sign or require, or leave Identity nil")
	}
	if cfg.Identity == nil && cfg.Auth != AuthOff {
		return nil, fmt.Errorf("%w: auth level %s needs an Identity", ErrNoAuthKey, cfg.Auth)
	}
	// Refused rather than read as one leg: a home end that handed every packet
	// up across a gap while the far end still had three legs carrying would
	// take the order out of a bond that is not down to one.
	if cfg.DeliverAtOnceOnOneLeg && cfg.Roam {
		return nil, errors.New("deliver-at-once-on-one-leg: the home end cannot tell " +
			"how many legs the far end has, so it cannot use this setting")
	}
	if cfg.ReorderDeadline == 0 {
		cfg.ReorderDeadline = 150 * time.Millisecond
	}
	if cfg.NackDelay == 0 {
		cfg.NackDelay = DefaultNackDelay
	}
	var recovery *adaptiveRecovery
	if cfg.AdaptiveRecovery {
		var err error
		if recovery, err = newAdaptiveRecovery(cfg.ReorderDeadline, cfg.MaxReorderDeadline); err != nil {
			return nil, err
		}
	}
	var local *net.UDPConn
	var err error
	cfg.Epoch = cfg.Join.epoch(cfg.Epoch)
	if cfg.sharesTunnelSide() {
		// No share of the packets until somebody gives it one.
		local, err = joinUDP(cfg.LocalBind, "", shareFilter(0))
	} else {
		local, err = net.ListenUDP("udp4", cfg.LocalBind)
	}
	if err != nil {
		return nil, err
	}
	SizeSocketBuffers(local, "the WireGuard side")
	sharePort(local, "the WireGuard side")
	// See NACK_MAX_DELAY_FRACTION: the ceiling on how long a gap may wait for
	// leg evidence is a property of the reorder deadline, not an independent
	// knob - an independent knob is how one number ends up being asked a
	// question it cannot answer, which is the whole shape of #108.
	nackMaxDelay := nackCeiling(cfg.ReorderDeadline)
	t := &Transport{
		cfg:         cfg,
		identity:    cfg.Identity,
		auth:        cfg.Auth,
		links:       make(map[uint8]*link),
		scheduler:   NewScheduler(),
		reassembler: NewReassembler(cfg.ReorderDeadline),
		nacks:       NewNackTracker(cfg.NackDelay, nackMaxDelay),
		retransmit:  NewRetransmitBuffer(DefaultRetransmitTTL, DefaultRetransmitDepth),
		classifier:  NewClassifier(cfg.Classifier),
		linkRX:      make(map[uint8]time.Time),
		linkRTT:     make(map[uint8]time.Duration),
		smoothRTT:   make(map[uint8]time.Duration),
		kaSent:      make(map[uint8]map[uint64]time.Time),
		local:       local,
		legs:        make(map[uint8]*legRecord),
		peerRTT:     make(map[uint8]peerReading),
		recovery:    recovery,
		started:     time.Now(),
		wake:        make(chan struct{}, 1),
		stop:        make(chan struct{}),
	}
	// Parity repairs a loss a few frames later. A quick request would buy the
	// same packet twice, so FEC keeps the ordinary wait.
	if !cfg.FEC.Enabled() {
		t.nacks.quickDelay = QuickNackDelay
	}
	t.lastClientNano.Store(t.started.UnixNano())
	t.takeover.notices = make(map[uint8]int)
	t.scheduler.SetDuplicateFanout(cfg.DuplicateFanout)
	t.reassembler.overtakeMaxBytes = cfg.OvertakeMaxBytes
	if cfg.FirstMaxKbps > 0 {
		if err := receiveTOS(local); err != nil {
			log.Printf("no packet goes first: the socket does not show its marks: %v", err)
		} else {
			t.first = newFirstLane(cfg.FirstMaxKbps, time.Now)
		}
	}
	if cfg.WGPeer != nil {
		t.wgPeer.Store(cfg.WGPeer)
	}
	// Built together or not at all. A transport that encoded parity but could
	// not decode it would spend the bandwidth and get none of the repair, and
	// the reverse would silently rely on a peer nobody configured.
	if cfg.FEC.Enabled() {
		t.fecEnc = NewFECEncoder(cfg.FEC.GroupSize)
		t.fecDec = NewFECDecoder()
		log.Printf("FEC on: one parity frame per %d data frames (%d%% overhead)",
			cfg.FEC.GroupSize, 100/cfg.FEC.GroupSize)
	}
	if cfg.Auth != AuthOff {
		// The KEY ID, never the key. See Identity.KeyID for why this is safe
		// to print and why it is worth printing: two ends showing different
		// ids is the difference between "the rollout is misconfigured" and
		// "the MAC is broken", and nothing else distinguishes them.
		log.Printf("header MAC %s (key %s, peer id %d)",
			cfg.Auth, cfg.Identity.KeyID(), cfg.Identity.ClientID)
	}
	if cfg.Auth.Signs() {
		// THE MTU MOVES AT THIS RUNG AND NOTHING ELSE WILL SAY SO. The agent
		// sizes the tunnel as (smallest leg MTU - 17); a signed frame carries
		// a 29-byte header, so a tunnel left at the old size puts full-length
		// packets 12 bytes over the leg and they fragment or vanish. Small
		// packets keep working throughout, which is what makes it look like a
		// routing problem rather than an MTU one.
		log.Printf("header MAC: frames now carry a %d-byte header (%d more than v2) - "+
			"the tunnel MTU must be (smallest leg MTU - %d) or full-size packets will fragment",
			HeaderLenV3, HeaderLenV3-HeaderLen, HeaderLenV3)
	}
	return t, nil
}

// signIdent is the credential to sign OUTBOUND frames with, or nil while the
// rung is below sign.
//
// Returning nil rather than branching at each call site is the point: every
// emit path already handles a nil identity by writing v2 bytes, so one
// function decides the wire version for keepalives, NACKs, retransmits, parity
// and data alike. A frame that forgot to ask would be an unauthenticated frame
// on an authenticated bond, and at the require rung the peer would drop it.
func (t *Transport) signIdent() *Identity {
	if t.auth.Signs() {
		return t.identity
	}
	return nil
}

// AddLink attaches a link. Safe mid-stream: sequence numbers are global, so
// the far end cannot tell the set changed. A link that will not bind is simply
// not available yet - an unplugged dongle must not stop the bond from running.
// dialFn is the socket opener, swappable in tests. Mirrors the Python
// transport's injectable socket_factory, and for the same reason: the real one
// binds a real interface, so without this seam the failure path could only be
// exercised on hardware that has one.
var dialFn = dial

// writeToUDPFn is the UDP write seam, swappable in tests to deterministically
// simulate a slow outbound socket without replacing net.UDPConn.
var writeToUDPFn = func(l *link, b []byte, addr *net.UDPAddr) error {
	return l.out.write(l.conn, b, nil, addr)
}

// waitToWrite sends when the leg has room.
func waitToWrite(l *link, b []byte, addr *net.UDPAddr) error {
	var class []byte
	if goesFirst(b) {
		class = expedited
	}
	_, _, err := l.conn.WriteMsgUDP(b, class, addr)
	return err
}

// joinLeg opens the port the other engine uses for this leg, or listens on at home.
func (t *Transport) joinLeg(ep LinkEndpoint) (*net.UDPConn, error) {
	addr := &net.UDPAddr{IP: net.IPv4zero, Port: ep.JoinPort}
	if ep.Listen != nil {
		addr = ep.Listen
	}
	if addr.Port == 0 {
		return nil, fmt.Errorf("no port of the other engine to join")
	}
	return joinUDP(addr, ep.Device, colourFilter(t.cfg.Join))
}

func (t *Transport) AddLink(ep LinkEndpoint) error {
	var conn *net.UDPConn
	var err error
	if t.opensItsOwn() {
		conn, err = dialFn(ep)
	} else {
		conn, err = t.joinLeg(ep)
	}
	if err != nil {
		log.Printf("link %s: cannot open socket (%v); skipping", ep.Name, err)
		return err
	}
	SizeSocketBuffers(conn, ep.Name)
	sharePort(conn, ep.Name)
	l := &link{ep: ep, conn: conn, lastRemote: udpAddrToAddrPort(ep.Remote)}
	l.remote.Store(ep.Remote)
	l.limiter.Store(NewRateLimiter(ep.MaxKbps))
	l.reserve.Store(ep.Reserve)

	var oldConn *net.UDPConn
	t.linkMu.Lock()
	if t.stopped.Load() {
		t.linkMu.Unlock()
		conn.Close()
		return net.ErrClosed
	}
	if old, exists := t.links[ep.PathID]; exists {
		oldConn = old.conn
		t.closedLegDrops += receiveDrops(oldConn)
	}
	rec := t.recordLocked(ep.PathID)
	rec.clearEvidence()
	// A socket that has just been opened has measured nothing: the times kept
	// for this path id belong to the leg this one replaces.
	t.forgetRTTLocked(ep.PathID)
	l.rec.Store(rec)
	t.links[ep.PathID] = l
	t.restUsedLocked(l)
	t.scheduler.AddPath(PathState{PathID: ep.PathID, Name: ep.Name, Weight: ep.Weight,
		Healthy: t.mayCarryLocked(ep.PathID)})
	// Seed the clock so a brand-new link does not read as "stale since the
	// epoch" for the one tick before its first keepalive is answered, which
	// would evict it before it ever had a chance to prove itself.
	t.linkRX[ep.PathID] = time.Now()
	// Register the reader before Close can take the lock and wait for it.
	t.wg.Add(1)
	t.linkMu.Unlock()
	t.wakeOnCarryingChange()
	if oldConn != nil {
		oldConn.Close()
	}
	go t.readLink(l)
	log.Printf("link up: %s via %s -> %s", ep.Name, ep.Device, ep.Remote)
	return nil
}

func (t *Transport) RemoveLink(id uint8) {
	t.linkMu.Lock()
	l, ok := t.links[id]
	if ok {
		t.closedLegDrops += receiveDrops(l.conn)
		delete(t.links, id)
		t.scheduler.RemovePath(id)
		delete(t.linkRX, id)
		delete(t.linkRTT, id)
		delete(t.smoothRTT, id)
		delete(t.kaSent, id)
		// Loss and bytes stay, see legRecord.
		rec := t.recordLocked(id)
		rec.hasReply = false
		rec.clearEvidence()
	}
	t.linkMu.Unlock()
	if ok {
		t.wakeOnCarryingChange()
		l.conn.Close() // unblocks its reader goroutine
	}
}

// wakeOnCarryingChange makes the event-driven ticker run a tick now, because
// the set of carrying legs just changed: with the setting on, a leg going down
// to one releases what was held on the next tick rather than at the deadline.
func (t *Transport) wakeOnCarryingChange() {
	if t.cfg.DeliverAtOnceOnOneLeg {
		t.signalWake()
	}
}

// setDeliverAtOnceLocked tells the reassembler whether a gap is a loss rather
// than a slow leg: the setting is on and exactly one leg carries, so there is
// no slower leg a missing packet could still be on (#648). Requires rxMu.
func (t *Transport) setDeliverAtOnceLocked() {
	if !t.cfg.DeliverAtOnceOnOneLeg {
		return
	}
	t.linkMu.RLock()
	t.rxCarrying = t.scheduler.carryingPaths(t.rxCarrying[:0])
	t.linkMu.RUnlock()
	t.reassembler.deliverAtOnce = len(t.rxCarrying) == 1
}

// RestSilentLinks takes every link out of the spray that has had no answer for
// longer than limit. The router's agent makes that call for the router; a phone
// has no agent. SendKeepalives goes on probing such a link, and its first answer
// puts it back (creditLink).
//
// It never leaves the phone without a link. When none is in, all go back in:
// there is nothing to choose between, and an older home answers no probe at all,
// so only a packet can bring an answer. That holds for links a send error took
// out, too.
//
// A silent link's round trip goes in any case. A probe that carries one tells
// home that answers arrive here (confirmsLeg), and that is no longer known.
func (t *Transport) RestSilentLinks(limit time.Duration) {
	now := time.Now()
	t.linkMu.Lock()
	defer t.linkMu.Unlock()
	for id := range t.links {
		if now.Sub(t.linkRX[id]) > limit {
			t.setHealthLocked(id, false)
			delete(t.linkRTT, id)
		}
	}
	if t.scheduler.HealthyCount() > 0 {
		return
	}
	for id := range t.links {
		t.setHealthLocked(id, true)
	}
}

func (t *Transport) SetLinkHealth(id uint8, healthy bool) {
	t.linkMu.Lock()
	t.setHealthLocked(id, healthy)
	t.linkMu.Unlock()
}

// LocalAddr is the loopback socket callers send plaintext to. Needed because
// a port of 0 means "pick one", and the caller cannot otherwise learn which.
func (t *Transport) LocalAddr() *net.UDPAddr {
	return t.local.LocalAddr().(*net.UDPAddr)
}

// Start starts the local reader and the periodic tick, and returns. Close ends
// them. Call it once, or Run instead. A Close that has already begun wins:
// this starts nothing.
func (t *Transport) Start() {
	t.startMu.Lock()
	defer t.startMu.Unlock()
	if t.stopped.Load() {
		return
	}
	t.wg.Add(2)
	go t.readLocal()
	go t.ticker()
	if t.cfg.TakeoverAfter > 0 {
		t.wg.Add(1)
		go t.watchTakeover()
	}
}

// Run is Start for a caller that has nothing else to do. Blocks until Close.
func (t *Transport) Run() {
	t.Start()
	t.wg.Wait()
}

func (t *Transport) Close() {
	if t.stopped.Swap(true) {
		return
	}
	// A Start under way has finished adding its goroutines by the time this
	// returns; a Start that begins after the swap finds the transport stopped
	// and adds nothing. Neither can add while Wait below is waiting.
	t.startMu.Lock()
	t.startMu.Unlock()
	close(t.stop)
	t.local.Close()
	t.linkMu.Lock()
	conns := make([]*net.UDPConn, 0, len(t.links))
	for _, l := range t.links {
		conns = append(conns, l.conn)
	}
	t.linkMu.Unlock()
	for _, c := range conns {
		c.Close()
	}
	t.wg.Wait()
}

// readLocal moves WireGuard's datagrams out onto the bond.
// ServeOnly names the one local socket whose packets go home and that gets home's
// packets. A phone calls it. The router does not: its WireGuard may move to
// another port, and the last one heard is served.
func (t *Transport) ServeOnly(peer *net.UDPAddr) { t.tunnelPeer.Store(peer) }

func (t *Transport) localPeer() *net.UDPAddr {
	if peer := t.tunnelPeer.Load(); peer != nil {
		return peer
	}
	return t.wgPeer.Load()
}

func (t *Transport) readLocal() {
	defer t.wg.Done()
	buf := make([]byte, 65535)
	oob := make([]byte, 64)
	wire := make([]byte, 0, 65535)
	var ids []uint8
	var frames [][]byte
	lastPeer := udpAddrToAddrPort(t.cfg.WGPeer)
	for {
		n, first, rawAddr, err := t.readWireGuard(buf, oob)
		if err != nil {
			select {
			case <-t.stop:
				return
			default:
				continue
			}
		}
		start := time.Now()
		// Remember where WireGuard is talking from, so decapsulated packets
		// can be handed back to it.
		addr := normalizeAddrPort(rawAddr)
		if only := t.tunnelPeer.Load(); only != nil && addr != udpAddrToAddrPort(only) {
			t.Stats.LocalRefused.Add(1)
			continue
		}
		if addr.IsValid() && addr != lastPeer {
			lastPeer = addr
			t.wgPeer.Store(net.UDPAddrFromAddrPort(addr))
		}

		// The tunnel's own overhead goes once and does not wake an idle bond.
		// Home sees the far side of the same handshake and leaves it alone.
		load, isClient := clientBytes(buf[:n])
		if isClient {
			t.lastClientNano.Store(start.UnixNano())
		}

		t.linkMu.Lock()
		size := n
		if first {
			size = 0 // whatever its size, like the smallest: at once, on the quickest leg
		}
		mode := t.classifier.ModeFor(size, t.scheduler.HealthyCount(), !isClient && !t.cfg.Roam, t.scheduler.hasQuickest)
		var seq uint64
		var flags uint8
		ids, seq, flags = t.scheduler.Plan(mode, ids[:0])
		t.linkMu.Unlock()
		// Also when no leg would take it: that is silence too.
		t.lastPayloadNano.Store(start.UnixNano())
		if len(ids) == 0 {
			t.Stats.NoPath.Add(1)
			continue
		}
		if first {
			flags |= FlagFirst
			t.Stats.SentFirst.Add(1)
		}

		// Frame and encrypt/sign completely outside all locks.
		ident := t.signIdent()
		wire = wire[:0]
		frames = frames[:0]
		for _, pathID := range ids {
			startOff := len(wire)
			wire = Frame{Seq: seq, PathID: pathID, Payload: buf[:n], Flags: flags, Epoch: t.cfg.Epoch}.
				AppendAs(wire, ident)
			frames = append(frames, wire[startOff:])
		}
		if t.sendBuiltFrames(buf[:n], ids, frames) {
			t.Stats.ClientTX.Add(uint64(load))
		}
		t.noteLoop(start)
	}
}

func containsPathID(ids []uint8, target uint8) bool {
	for _, id := range ids {
		if id == target {
			return true
		}
	}
	return false
}

// sendBuiltFrames forwards the framed packets, fails over to backup links on
// send failure, records retransmit state, and emits FEC parity if enabled.
// Called unlocked from readLocal. Reports whether any copy left.
func (t *Transport) sendBuiltFrames(payload []byte, ids []uint8, frames [][]byte) bool {
	firstEncoded, firstSent := -1, -1
	for i, id := range ids {
		wire := frames[i]
		if firstEncoded < 0 && len(wire) > 0 {
			firstEncoded = i
		}
		if t.sendOn(id, wire) && firstSent < 0 {
			firstSent = i
		}
	}
	if firstEncoded < 0 {
		return false
	}
	seq := frameSeq(frames[firstEncoded])
	recordedPath := ids[firstEncoded]
	sent := firstSent >= 0
	sentIDs := ids
	if firstSent >= 0 {
		recordedPath = ids[firstSent]
	} else {
		t.linkMu.RLock()
		candidates := t.scheduler.carryingPaths(nil)
		// The strongest leg first, as in _send_backup of transport.py.
		slices.SortStableFunc(candidates, func(a, b uint8) int {
			pa, _ := t.scheduler.Path(a)
			pb, _ := t.scheduler.Path(b)
			return cmp.Compare(pb.Weight, pa.Weight)
		})
		t.linkMu.RUnlock()
		ident := t.signIdent()
		for _, backupID := range candidates {
			if containsPathID(ids, backupID) {
				continue
			}
			wire := Frame{
				Seq:     seq,
				PathID:  backupID,
				Payload: payload,
				Flags:   frames[firstEncoded][3] & FlagFirst,
				Epoch:   t.cfg.Epoch,
			}.PackAuth(ident, t.auth)
			if t.sendOn(backupID, wire) {
				recordedPath = backupID
				sent = true
				sentIDs = []uint8{backupID}
				break
			}
		}
	}
	t.retxMu.Lock()
	wasEmpty := t.retransmit.Len() == 0
	t.retransmit.Record(seq, payload, recordedPath)
	t.retxMu.Unlock()
	if wasEmpty {
		t.signalWake()
	}
	if t.fecEnc != nil {
		// An encoded frame still goes into FEC if the socket could not send it.
		// This keeps the group consecutive and lets parity recover that frame.
		t.sendParity(seq, payload, sentIDs)
	}
	return sent
}

// acceptEpochLocked enforces peer epoch tracking and stream-restart takeover.
//
// Only data may claim a restart, or the answer to a probe still outstanding on
// this leg (#334): a restarted home only answers, and the agent has withdrawn
// the route by then, so no data would ever come to prove it. The answer is no
// blind forgery, since its sender has to know the probe.
//
// Requires t.rxMu. Any pooled buffers discarded by ResetStream are appended to
// owned so the caller can return them to oooBufPool after releasing t.rxMu.
func (t *Transport) acceptEpochLocked(f Frame, l *link, owned *[]*[]byte) bool {
	if !t.opensItsOwn() && t.cfg.Join.foreign(f.Epoch) {
		return false
	}
	known := t.havePeerEpoch && f.Epoch == t.peerEpoch
	if !known {
		idle := t.lastGoodFrame.IsZero() || time.Since(t.lastGoodFrame) > epochTakeoverIdle
		answered := idle && t.answersProbe(f, l)
		data := !f.IsKeepalive() && !f.IsNack() && !f.IsParity()
		if !t.havePeerEpoch || (idle && (data || answered)) {
			if t.havePeerEpoch {
				log.Printf("peer restarted (epoch %d -> %d); resetting stream",
					t.peerEpoch, f.Epoch)
				t.reassembler.resetStreamWithOwned(owned)
				// Same reason, one layer along: the tracker's per-leg
				// marks are sequence numbers from a stream that no
				// longer exists, and because they only ever move
				// forward a stale one would sit above every sequence of
				// the new stream and wave every gap through (#108).
				t.nacks.ResetStream()
				t.resetProbes(f, l, answered)
				if t.fecDec != nil {
					t.fecDec.ResetStream()
				}
			}
			t.peerEpoch, t.havePeerEpoch = f.Epoch, true
			known = true
		} else {
			return false
		}
	}
	t.lastGoodFrame = time.Now()
	return true
}

// creditLink records a valid received frame on link l (updating linkRX and
// marking the path healthy) if l is still registered. Returns false if l was
// removed or replaced in the meantime.
func (t *Transport) creditLink(l *link, addr netip.AddrPort, kaReplySeq uint64, isKAReply bool) bool {
	if t.cfg.Roam {
		l.maybeRoam(addr)
	}
	now := time.Now()
	nowNano := now.UnixNano()

	// Fast path: when this is not a keepalive reply, the link is already
	// registered and healthy, and linkRX was updated within the last 10ms,
	// avoid taking an exclusive linkMu write lock on every received packet.
	if !isKAReply {
		if prev := l.lastRXNano.Load(); prev != 0 && nowNano-prev < int64(10*time.Millisecond) {
			t.linkMu.RLock()
			active := t.links[l.ep.PathID] == l
			healthy := false
			if active {
				if ps, ok := t.scheduler.Path(l.ep.PathID); ok {
					healthy = ps.Healthy
				}
			}
			t.linkMu.RUnlock()
			if !active {
				return false
			}
			if healthy {
				return true
			}
		}
	}

	t.linkMu.Lock()
	if t.links[l.ep.PathID] != l {
		t.linkMu.Unlock()
		return false
	}
	// Credit the leg BEFORE inspecting the frame type. Any well-formed
	// frame proves the leg round-trips, and on a busy bond real data is
	// the more common proof. Receiving must also be able to UNDO a
	// demotion: nothing else on the home side ever marks a link healthy
	// again, so one transient send error would otherwise be permanent.
	t.linkRX[l.ep.PathID] = now
	l.lastRXNano.Store(nowNano)
	t.heardLocked(l.ep.PathID)
	// Not for a leg the agent holds at zero: that one is out on purpose.
	if ps, ok := t.scheduler.Path(l.ep.PathID); ok && (ps.Weight > 0 || l.reserve.Load()) {
		t.setHealthLocked(l.ep.PathID, true)
	}
	if isKAReply {
		t.settleReplyLocked(l.ep.PathID, kaReplySeq, now)
	}
	t.linkMu.Unlock()
	return true
}

// creditFrame is creditLink for a frame of wireLen bytes off the socket.
func (t *Transport) creditFrame(l *link, addr netip.AddrPort, f Frame, wireLen int) bool {
	if !t.creditLink(l, addr, f.Seq, f.IsKeepalive() && f.IsKeepaliveReply()) {
		return false
	}
	l.rec.Load().rx.Add(uint64(wireLen + ipv4UDPHeaderBytes))
	return true
}

// readLink moves bond frames back up into WireGuard.
func (t *Transport) readLink(l *link) {
	defer t.wg.Done()
	buf := make([]byte, 65535)
	plain := make([]byte, 0, 65535)
	var fecBuf []byte
	out := make([][]byte, 0, 8)
	owned := make([]*[]byte, 0, 8)
	for {
		n, addr, err := l.conn.ReadFromUDPAddrPort(buf)
		if err != nil {
			select {
			case <-t.stop:
				return
			default:
				return // socket closed by RemoveLink
			}
		}
		start := time.Now()
		// UnpackAuthInto at the off rung IS Unpack, so the v2 router path is
		// unchanged. Above it, a v3 frame is verified against the shared key
		// and a v2 frame is accepted only while the rung still tolerates
		// legacy - which is what carries a mixed-version fleet. See auth.go.
		f, authed, perr := UnpackAuthInto(buf[:n], t.identity, t.auth, plain[:0])
		if perr != nil {
			if errors.Is(perr, ErrUnauthenticated) {
				// A forgery, a key mismatch, or a peer that has not moved up
				// the ladder yet. Counted apart from malformed input so the
				// three can be told apart from the outside.
				t.Stats.MACRejected.Add(1)
				continue
			}
			// Bytes off the internet: malformed input is expected, not a bug.
			t.Stats.Malformed.Add(1)
			continue
		}
		if t.auth != AuthOff {
			if authed {
				t.Stats.MACVerified.Add(1)
			} else {
				t.Stats.MACLegacy.Add(1)
			}
		}
		t.Stats.Received.Add(1)

		// A frame that was mid-flight when RemoveLink (or a replacing
		// AddLink) ran belongs to a link that is no longer registered. Do not
		// let it re-create linkRX or mark a removed path healthy (#389).
		t.linkMu.RLock()
		active := t.links[l.ep.PathID] == l
		t.linkMu.RUnlock()
		if !active {
			continue
		}

		// NOTHING BELOW THIS POINT IS AUTHENTICATED AT THE OFF AND OBSERVE
		// RUNGS, so be careful what a stranger's packet is allowed to do. At
		// the require rung it is: `authed` is true for every frame that gets
		// here, and the epoch heuristics below become a second line rather
		// than the only one.
		//
		// This is a public UDP port. Anyone can send a well-formed 17-byte
		// header, and the only thing separating a real peer from an attacker
		// is the 32-bit epoch. Three side effects have to be gated on it or a
		// single spoofed datagram is enough to take the tunnel:
		//
		//   roaming        - moves where every reply goes, i.e. hands the
		//                    tunnel to whoever spoke last (hijack)
		//   NACK answers   - 17 bytes in, up to 1400 out, to a source we never
		//                    verified (an 80x reflector)
		//   keepalive rep. - a smaller reflector on the same principle
		//
		// The epoch is trust-on-first-use and only a real peer can plausibly
		// guess it once established, so a running tunnel cannot be stolen
		// without 32 bits of luck. A restart is still honoured, but only from
		// a DATA frame and only once the current stream has actually gone
		// quiet - otherwise an attacker flips the epoch repeatedly and resets
		// the stream at will, which is a denial of service even without a
		// hijack. Proper authentication needs a keyed MAC over the header; the
		// keys already exist, and that is tracked separately.
		switch {
		case f.IsNack():
			t.rxMu.Lock()
			ok := t.acceptEpochLocked(f, l, nil)
			t.rxMu.Unlock()
			if !ok {
				// Wrong epoch on a live tunnel: someone else's packet.
				t.Stats.Unauthenticated.Add(1)
				continue
			}
			if !t.creditFrame(l, addr, f, n) {
				continue
			}
			t.Stats.NacksReceived.Add(1)
			t.answerNack(f.Seq)

		case f.IsKeepalive():
			t.rxMu.Lock()
			ok := t.acceptEpochLocked(f, l, nil)
			t.rxMu.Unlock()
			if !ok {
				t.Stats.Unauthenticated.Add(1)
				continue
			}
			if !t.creditFrame(l, addr, f, n) {
				continue
			}
			t.notePeerRTT(f)
			if !f.IsKeepaliveReply() && !t.resting(l) {
				// Answer on the SAME leg it arrived on. Replying over whichever
				// link the scheduler likes would measure that link instead.
				reply := Frame{Seq: f.Seq, PathID: l.ep.PathID,
					Flags: FlagKeepalive | FlagKeepaliveReply,
					Epoch: t.cfg.Epoch}.PackAuth(t.signIdent(), t.auth)
				t.sendControlOn(l.ep.PathID, reply)
			}

		case f.IsParity():
			// Parity is NOT tunnel payload and must never reach the reassembler:
			// handed up as data it would be delivered to WireGuard as XOR bytes.
			// This case fires even when FEC is off here, because a frame this
			// build cannot interpret is exactly the frame that must not be
			// forwarded - see recoverLocked.
			t.deliverMu.Lock()
			t.rxMu.Lock()
			if !t.acceptEpochLocked(f, l, nil) {
				t.rxMu.Unlock()
				t.deliverMu.Unlock()
				t.Stats.Unauthenticated.Add(1)
				continue
			}
			seq, payload, ok := t.recoverLocked(f)
			t.setDeliverAtOnceLocked()
			needWake := false
			if ok {
				// Copy out of t.fecDec.scratch before Push: on the in-order
				// fast path Push returns a slice aliasing f.Payload, which must
				// stay valid after t.rxMu.Unlock() while deliver writes to the
				// local socket.
				fecBuf = append(fecBuf[:0], payload...)
				// Resolve BEFORE anything else: the gap that was about to be NACKed
				// is closed, and a NACK for a sequence FEC already repaired is a
				// round trip spent on a packet that is sitting in the buffer.
				//
				// provesLeg is false: the recovered sequence's ORIGINAL leg is
				// unknown (it is reconstructed from XOR across the group, not
				// received from any single one), and f.PathID here names the leg
				// the PARITY frame itself travelled on, not the leg that carried
				// - or lost - the frame being recovered. Crediting that leg would
				// attribute progress to the wrong one, exactly the mistake
				// FLAG_RETRANSMIT exists to avoid (#108).
				t.nacks.Resolve(seq, 0, false)
				owned = owned[:0]
				out = t.reassembler.pushWithOwned(Frame{Seq: seq, Epoch: f.Epoch, Payload: fecBuf}, out[:0], &owned)
				if missing := t.reassembler.MissingSince(nil); len(missing) > 0 {
					t.nacks.NoteGap(missing)
				}
				t.nacks.ForgetBefore(t.reassembler.nextSeq)
				needWake = t.reassembler.Buffered() > 0 || t.nacks.Pending() > 0
			}
			t.rxMu.Unlock()
			if needWake {
				t.signalWake()
			}
			// Credit the leg only if still registered (#389), but always deliver
			// payloads the reassembler already drained and advanced nextSeq past.
			t.creditFrame(l, addr, f, n)
			if ok {
				t.deliver(t.localPeer(), out)
			}
			t.deliverMu.Unlock()
			releasePayloads(owned)
			owned = owned[:0]

		default:
			owned = owned[:0]
			t.deliverMu.Lock()
			t.rxMu.Lock()
			if !t.acceptEpochLocked(f, l, &owned) {
				t.rxMu.Unlock()
				t.deliverMu.Unlock()
				t.Stats.Unauthenticated.Add(1)
				continue
			}
			if t.fecDec != nil {
				// Remembered before the reassembler sees it: Push takes ownership
				// of the ordering decision and drops duplicates, but the decoder
				// needs every copy of the payload it can get, including ones the
				// reassembler will discard.
				t.fecDec.Observe(f.Seq, f.Payload)
			}
			// The shared receive path: a resend is not credited to the leg it
			// arrived on (#108, FlagRetransmit), and a re-anchor inside Push
			// moves the NACK tracker into the new sequence space with it.
			var needWake bool
			t.setDeliverAtOnceLocked()
			out, needWake = pushAndTrackWithWakeOwned(t.reassembler, t.nacks, f, out[:0], &owned)
			t.rxMu.Unlock()
			if needWake {
				t.signalWake()
			}
			t.creditFrame(l, addr, f, n)
			t.deliver(t.localPeer(), out)
			t.deliverMu.Unlock()
			releasePayloads(owned)
			owned = owned[:0]
		}
		t.noteLoop(start)
	}
}

func (t *Transport) deliver(peer *net.UDPAddr, payloads [][]byte) {
	if peer == nil {
		return
	}
	for _, p := range payloads {
		if _, err := t.local.WriteToUDP(p, peer); err != nil {
			// Local delivery failing is not fatal; wg may simply be restarting.
			t.Stats.LocalSendErrors.Add(1)
			continue
		}
		if load, isClient := clientBytes(p); isClient {
			t.Stats.ClientRX.Add(uint64(load))
			t.lastClientNano.Store(time.Now().UnixNano())
		}
	}
}

// sendOn looks up link id under linkMu.RLock and sends wire unlocked.
func (t *Transport) sendOn(id uint8, wire []byte) bool {
	return t.sendOnMode(id, wire, false)
}

func (t *Transport) sendControlOn(id uint8, wire []byte) bool {
	return t.sendOnMode(id, wire, true)
}

func (t *Transport) sendOnMode(id uint8, wire []byte, control bool) bool {
	// A failed encoding never spends link budget or reaches the socket.
	if len(wire) == 0 {
		return false
	}
	t.linkMu.RLock()
	l, ok := t.links[id]
	t.linkMu.RUnlock()
	if !ok {
		return false
	}
	return t.sendOnLinkMode(l, wire, control, 1)
}

// sendOnLink enforces the link rate limit and writes wire to the link's UDP
// socket with no Transport lock held.
func (t *Transport) sendOnLink(l *link, wire []byte) bool {
	return t.sendOnLinkMode(l, wire, false, 1)
}

func (t *Transport) sendControlOnLink(l *link, wire []byte) bool {
	return t.sendOnLinkMode(l, wire, true, 1)
}

// A full buffer has room again within milliseconds, but data takes it at once. Without
// these tries a busy leg answered no probe for up to two seconds.
const (
	probeTries    = 10
	probeTryEvery = 5 * time.Millisecond
)

// carriesAlone says whether this leg is the only one that carries.
func (t *Transport) carriesAlone(id uint8) bool {
	t.linkMu.RLock()
	defer t.linkMu.RUnlock()
	carrying := t.scheduler.carryingPaths(nil)
	return len(carrying) == 1 && carrying[0] == id
}

func (t *Transport) sendOnLinkMode(l *link, wire []byte, control bool, tries int) bool {
	if len(wire) == 0 {
		return false
	}
	remote := l.remote.Load()
	// A roaming listener has no destination until a frame teaches it one.
	if t.cfg.Roam && remote == nil {
		return false
	}
	// THE CAP IS ENFORCED HERE, at the last point before the bytes leave, so
	// nothing can route around it. A refused frame is not queued and not
	// retried on this link: the caller has other legs, and delaying a frame on
	// a deliberately-tiny link would add latency to a bond whose whole purpose
	// is to avoid it. Control frames pinned to this leg may borrow briefly from
	// controlOverdraftBytes while still debiting the link's budget.
	lim := l.limiter.Load()
	allowed := false
	if control {
		allowed = lim.AllowControl(len(wire))
	} else {
		allowed = lim.Allow(len(wire))
	}
	if !allowed {
		t.Stats.RateLimited.Add(1)
		return false
	}
	write := writeToUDPFn
	if goesFirst(wire) {
		write = writeFirst
	}
	err := write(l, wire, remote)
	if errors.Is(err, syscall.EAGAIN) && t.carriesAlone(l.ep.PathID) {
		// No other leg is held up by waiting, and the frame has nowhere else to go.
		err = waitToWrite(l, wire, remote)
	}
	for ; errors.Is(err, syscall.EAGAIN) && tries > 1; tries-- {
		time.Sleep(probeTryEvery)
		err = write(l, wire, remote)
	}
	if err != nil {
		t.Stats.SendErrors.Add(1)
		if errors.Is(err, syscall.ENOBUFS) || errors.Is(err, syscall.EAGAIN) {
			// The leg works and has more to send than it can carry. It stays, as in
			// _send_on of transport.py, which says why (#750).
			t.Stats.SendBufferFull.Add(1)
			return false
		}
		// Expected whenever a link drops mid-flight. Mark it unhealthy so the
		// scheduler stops choosing it and carry on - one dead link is the
		// situation this whole system exists to survive.
		t.linkMu.Lock()
		if t.links[l.ep.PathID] == l {
			t.setHealthLocked(l.ep.PathID, false)
		}
		t.linkMu.Unlock()
		return false
	}
	t.Stats.Sent.Add(1)
	l.rec.Load().tx.Add(uint64(len(wire) + ipv4UDPHeaderBytes))
	return true
}

// pickResendPath chooses which leg answers a NACK, given the currently healthy
// paths and the path that just lost the packet.
//
// Pure so it can be tested without sockets: this decision used to live inline,
// iterating the transport's link map, and was consequently at 0% coverage.
//
// Two-tier, matching Python's _answer_nack exactly: prefer a healthy path that
// is NOT the one that just dropped it, fall back to any healthy path, and give
// up if none are healthy. The fallback can legitimately be `avoid` when it is
// the only healthy leg left - one more try down a lossy link beats not
// answering at all - but it is a LAST resort, not the first thing reached for.
func pickResendPath(healthy []uint8, avoid uint8) (uint8, bool) {
	for _, id := range healthy {
		if id != avoid {
			return id, true
		}
	}
	if len(healthy) > 0 {
		return healthy[0], true
	}
	return 0, false
}

func orderResendPaths(healthy []uint8, avoid uint8) []uint8 {
	if len(healthy) == 0 {
		return nil
	}
	candidates := make([]uint8, 0, len(healthy))
	hasAvoid := false
	for _, id := range healthy {
		if id == avoid {
			hasAvoid = true
			continue
		}
		candidates = append(candidates, id)
	}
	if hasAvoid {
		candidates = append(candidates, avoid)
	}
	return candidates
}

// answerNack resends a NACKed sequence on a healthy path other than the one
// that lost it. Acquires retxMu and linkMu separately and runs crypto and I/O
// unlocked.
func (t *Transport) answerNack(seq uint64) {
	t.retxMu.Lock()
	payload, avoid, ok := t.retransmit.OnNack(seq)
	t.retxMu.Unlock()
	if !ok {
		return
	}
	// Health-filtered. This used to walk t.links directly, so a retransmit -
	// the one packet the system is trying hardest to deliver - could go out on
	// a leg the scheduler had already marked dead, and a UDP write to a dead
	// cellular leg usually succeeds locally and simply vanishes. Python has
	// filtered through scheduler.healthy_paths since the original.
	t.linkMu.RLock()
	carrying := t.scheduler.carryingPaths(nil)
	t.linkMu.RUnlock()
	// FlagRetransmit says on the wire that this is an ANSWER, not the
	// original arriving late - see FlagRetransmit and the leg-progress gate
	// in retransmit.go (#108). An unmarked resend is indistinguishable from
	// the original, which is the one distinction a receiving Go end needs to
	// avoid crediting the wrong leg with forward progress.
	// Every failed attempt is already counted inside sendOn (SendErrors
	// on socket write failure, RateLimited on cap refusal); do not double-count
	// if all candidates fail or if no carrying paths are healthy during outage.
	ident := t.signIdent()
	for _, target := range orderResendPaths(carrying, avoid) {
		wire := Frame{
			Seq:     seq,
			PathID:  target,
			Payload: payload,
			Flags:   FlagRetransmit,
			Epoch:   t.cfg.Epoch,
		}.PackAuth(ident, t.auth)
		if t.sendOn(target, wire) {
			return
		}
	}
}

// sendParity folds one just-sent data frame into the FEC group and, once
// the group is complete, puts its parity on a leg that carried as little of the
// group as possible. Owned exclusively by readLocal; runs XOR, signing, and
// socket writes outside all locks.
//
// THE PARITY FRAME CARRIES THE GROUP'S BASE SEQUENCE IN ITS HEADER, which is
// deliberate rather than incidental. A receiver that does not know FlagParity -
// the Python home end - dedupes by sequence, so in the common case where the
// base frame arrived the parity is dropped there as a duplicate rather than
// delivered as payload. That is a seatbelt, not a licence: the case where the
// base frame is the one that was lost still hands XOR bytes to WireGuard, which
// rejects them on the MAC. FEC stays off unless both ends are Go.
func (t *Transport) sendParity(seq uint64, payload []byte, ids []uint8) {
	par, ready := t.fecEnc.Add(seq, payload, ids)
	t.fecGroupsReset.Store(t.fecEnc.Stats.GroupsReset)
	if !ready {
		return
	}
	t.linkMu.RLock()
	t.fecCarrying = t.scheduler.carryingPaths(t.fecCarrying[:0])
	t.linkMu.RUnlock()
	target, found := pickParityPath(t.fecCarrying, par.Paths)
	if !found {
		return // total outage: the data did not go out either
	}
	t.fecWire = Frame{Seq: par.BaseSeq, PathID: target, Flags: FlagParity,
		Payload: par.Payload, Epoch: t.cfg.Epoch}.
		AppendAuth(t.fecWire[:0], t.signIdent(), t.auth)
	if t.sendOn(target, t.fecWire) {
		t.fecEnc.Stats.ParitySent++
		t.fecParitySent.Add(1)
	}
}

// recoverLocked turns an arriving parity frame into the one data frame its
// group is missing. Requires t.rxMu.
//
// With FEC OFF this is where a parity frame dies. It is counted as malformed,
// which is the honest reading: a datagram this build cannot interpret, dropped
// rather than forwarded. Counting it matters because the alternative is a
// silent drop, and a silent drop is how a misconfigured pair looks exactly like
// a working one.
func (t *Transport) recoverLocked(f Frame) (uint64, []byte, bool) {
	if t.fecDec == nil {
		t.Stats.Malformed.Add(1)
		return 0, nil, false
	}
	return t.fecDec.OnParity(f.Payload)
}

// SendKeepalives probes every link, including ones currently marked unhealthy.
// Probing only healthy links would make "unhealthy" absorbing: a leg demoted
// once could never produce the evidence needed to come back, and a bond that
// cannot recover a recovered link is not a bond.
// How many unanswered probes one leg may have outstanding. Eight is far longer
// than any round trip worth measuring; a leg silent past that is judged by its
// rx age, not its RTT.
const kaOutstandingMax = 8

func (t *Transport) SendKeepalives() {
	type kaTarget struct {
		l       *link
		id      uint8
		probe   uint64
		payload []byte
	}
	now := time.Now()
	t.linkMu.Lock()
	targets := make([]kaTarget, 0, len(t.links))
	for id, l := range t.links {
		if l.reserve.Load() && !t.takeover.active {
			continue // it stays silent
		}
		t.kaProbe++
		probe := t.kaProbe
		targets = append(targets, kaTarget{l: l, id: id, probe: probe, payload: t.probePayloadLocked(id)})
		// Record the send timestamp before WriteToUDP so a fast loopback reply
		// cannot arrive before kaSent holds the probe entry.
		outstanding := t.kaSent[id]
		if outstanding == nil {
			outstanding = make(map[uint64]time.Time)
			t.kaSent[id] = outstanding
		}
		outstanding[probe] = now
		t.recordLocked(id).current[probe] = struct{}{}
	}
	t.linkMu.Unlock()

	ident := t.signIdent()
	for _, tgt := range targets {
		// The probe's OWN identifier, where a data frame carries its sequence.
		// Every responder already echoes Seq back unchanged, so this needs
		// nothing new on the wire and an old peer still interoperates. A
		// keepalive returns before the reassembler, so a non-zero Seq here
		// never reaches the data stream.
		wire := Frame{Seq: tgt.probe, PathID: tgt.id, Flags: FlagKeepalive, Payload: tgt.payload,
			Epoch: t.cfg.Epoch}.PackAuth(ident, t.auth)
		sent := t.sendOnLinkMode(tgt.l, wire, true, probeTries)
		t.linkMu.Lock()
		if t.links[tgt.id] == tgt.l {
			if sent {
				t.expireProbesLocked(tgt.id, now)
			} else {
				delete(t.kaSent[tgt.id], tgt.probe)
				delete(t.recordLocked(tgt.id).current, tgt.probe)
			}
		}
		t.linkMu.Unlock()
	}
	t.adapt(now)
}

// signalWake notifies the event-driven deadline timer goroutine without
// blocking when a wakeup is already pending.
func (t *Transport) signalWake() {
	select {
	case t.wake <- struct{}{}:
	default:
	}
}

// nextDeadlineLocked returns the earliest deadline across the reassembler and
// NACK tracker, or false when neither has a pending deadline. Requires t.rxMu.
func (t *Transport) nextDeadlineLocked() (time.Time, bool) {
	rd, hasR := t.reassembler.NextDeadline()
	nd, hasN := t.nacks.NextDeadline()
	if !hasR {
		return nd, hasN
	}
	if !hasN || rd.Before(nd) {
		return rd, true
	}
	return nd, true
}

func stopTimer(tm *time.Timer, armed *bool) {
	if tm == nil || !*armed {
		return
	}
	if !tm.Stop() {
		select {
		case <-tm.C:
		default:
		}
	}
	*armed = false
}

// tickOnce advances the reassembler past expired gaps, drops abandoned
// sequences from the NACK tracker, and collects any NACKs that are now due.
func (t *Transport) tickOnce(out [][]byte, due []uint64) ([][]byte, []uint64) {
	out, due, _, _ = t.tickOnceDeadline(out, due, nil)
	return out, due
}

func (t *Transport) tickOnceDeadline(out [][]byte, due []uint64, owned *[]*[]byte) ([][]byte, []uint64, time.Time, bool) {
	t.rxMu.Lock()
	t.setDeliverAtOnceLocked()
	out = t.reassembler.tickWithOwned(out[:0], owned)
	// A gap the deadline just gave up on is not worth a NACK any more.
	t.nacks.ForgetBefore(t.reassembler.nextSeq)
	due = t.nacks.Due(due[:0])
	deadline, hasDeadline := t.nextDeadlineLocked()
	t.rxMu.Unlock()
	if t.retransmit != nil {
		t.retxMu.Lock()
		t.retransmit.Sweep()
		if rd, ok := t.retransmit.NextDeadline(); ok && (!hasDeadline || rd.Before(deadline)) {
			deadline, hasDeadline = rd, true
		}
		t.retxMu.Unlock()
	}
	return out, due, deadline, hasDeadline
}

// ticker releases packets stuck behind a gap that has outlived the deadline,
// and sends NACKs that have come due. It sleeps completely with no active timer
// when no gaps or NACKs are pending.
func (t *Transport) ticker() {
	defer t.wg.Done()
	var tm *time.Timer
	armed := false
	defer func() { stopTimer(tm, &armed) }()

	var due []uint64
	out := make([][]byte, 0, 8)
	owned := make([]*[]byte, 0, 8)
	for {
		var timerC <-chan time.Time
		if armed {
			timerC = tm.C
		}
		select {
		case <-t.stop:
			return
		case <-t.wake:
		case <-timerC:
			armed = false
		}

		var deadline time.Time
		var hasDeadline bool
		owned = owned[:0]
		t.deliverMu.Lock()
		out, due, deadline, hasDeadline = t.tickOnceDeadline(out, due, &owned)
		t.deliver(t.localPeer(), out)
		t.deliverMu.Unlock()

		for _, seq := range due {
			t.sendNack(seq)
		}
		releasePayloads(owned)
		owned = owned[:0]
		t.adapt(time.Now())

		stopTimer(tm, &armed)
		if hasDeadline {
			wait := time.Until(deadline)
			if wait < 0 {
				wait = 0
			}
			if tm == nil {
				tm = time.NewTimer(wait)
			} else {
				tm.Reset(wait)
			}
			armed = true
		}
	}
}

// sendNack asks the far end for a missing sequence, on a leg that carries. A leg
// held out at weight zero counts as healthy but may lead nowhere. The frame names
// the leg it leaves on: home answers and accounts by that number.
func (t *Transport) sendNack(seq uint64) {
	t.linkMu.RLock()
	carrying := t.scheduler.carryingPaths(nil)
	t.linkMu.RUnlock()
	for _, id := range carrying {
		wire := Frame{Seq: seq, PathID: id, Flags: FlagNack,
			Epoch: t.cfg.Epoch}.PackAuth(t.signIdent(), t.auth)
		if t.sendOn(id, wire) {
			return
		}
	}
}

func (t *Transport) noteLoop(start time.Time) {
	us := uint64(time.Since(start).Microseconds() * 100)
	prev := t.loopUS.Load()
	if prev == 0 {
		t.loopUS.Store(us)
		return
	}
	t.loopUS.Store((prev*99 + us) / 100)
}

// StatsSnapshot mirrors the Python stats_dict so both implementations feed the
// same Datadog series.
func (t *Transport) StatsSnapshot() map[string]any {
	// Strict lock order: rxMu -> linkMu -> retxMu.
	t.rxMu.Lock()
	defer t.rxMu.Unlock()
	t.linkMu.RLock()
	defer t.linkMu.RUnlock()
	t.retxMu.Lock()
	defer t.retxMu.Unlock()

	snap := t.statsSnapshotLocked()
	// The auth section appears ONLY above the off rung, for the same reason as
	// the fec section below: with the MAC off, the agent must be handed exactly
	// the keys it parses today. It is also the thing a rollout is watched with
	// - `legacy` falling to zero at both ends is the evidence that require is
	// safe to enable, and `rejected` climbing is the evidence it is not.
	if t.auth != AuthOff {
		snap["auth"] = map[string]any{
			"level":    t.auth.String(),
			"key_id":   t.identity.KeyID(), // one-way; never the key itself
			"key":      t.identity.KeyID(), // the name the Python document uses
			"verified": t.Stats.MACVerified.Load(),
			"legacy":   t.Stats.MACLegacy.Load(),
			"rejected": t.Stats.MACRejected.Load(),
		}
	}
	// Only a phone names its tunnel, so the router's document stays as it is.
	if t.tunnelPeer.Load() != nil {
		snap["local_refused"] = t.Stats.LocalRefused.Load()
	}
	// The fec section appears ONLY when FEC is on. Python emits no such section,
	// so a build with FEC off must hand the agent exactly the keys it parses
	// today - the same reasoning that keeps the wire bytes identical.
	if t.fecEnc != nil && t.fecDec != nil {
		snap["fec"] = map[string]uint64{
			"parity_sent":      t.fecParitySent.Load(),
			"groups_reset":     t.fecGroupsReset.Load(),
			"parity_received":  t.fecDec.Stats.ParityReceived,
			"recovered":        t.fecDec.Stats.Recovered,
			"unrecoverable":    t.fecDec.Stats.Unrecoverable,
			"malformed_parity": t.fecDec.Stats.MalformedParity,
		}
	}
	return snap
}

// statsSnapshotLocked is the section set both roles have always reported.
// Requires rxMu, linkMu.RLock, and retxMu.
func (t *Transport) statsSnapshotLocked() map[string]any {
	now := time.Now()
	clientTX, clientRX := t.Stats.ClientTX.Load(), t.Stats.ClientRX.Load()
	var heard time.Time
	healthy := 0
	legDrops := t.closedLegDrops
	for id, l := range t.links {
		legDrops += receiveDrops(l.conn)
		if at, ok := t.linkRX[id]; ok && at.After(heard) {
			heard = at
		}
		// A peer that vanishes causes no send error, so the scheduler's flag
		// alone would call its leg healthy for ever (#4).
		if ps, ok := t.scheduler.Path(id); ok && ps.Healthy && t.reachedLocked(id, now) {
			healthy++
		}
	}
	if heard.IsZero() {
		heard = t.started // nothing heard yet, but still a number to alert on
	}
	return map[string]any{
		"client_payload_bytes": clientTX + clientRX,
		"client_idle_s":        tenths(t.clientIdle(now)),
		"peer_silent_s":        tenths(now.Sub(heard)),
		"recovery":             t.recoverySnapshotLocked(),
		"transport": map[string]uint64{
			"sent": t.Stats.Sent.Load(), "received": t.Stats.Received.Load(),
			"send_errors": t.Stats.SendErrors.Load(), "malformed": t.Stats.Malformed.Load(),
			"nacks_received": t.Stats.NacksReceived.Load(), "no_path": t.Stats.NoPath.Load(),
			"rate_limited": t.Stats.RateLimited.Load(), "unauthenticated": t.Stats.Unauthenticated.Load(),
			"client_payload_tx_bytes": clientTX, "client_payload_rx_bytes": clientRX,
			"leg_receive_drops": legDrops, "local_receive_drops": receiveDrops(t.local),
			"send_buffer_full":  t.Stats.SendBufferFull.Load(),
			"takeovers":         t.Stats.Takeovers.Load(),
			"sent_first":        t.Stats.SentFirst.Load(),
			"local_send_errors": t.Stats.LocalSendErrors.Load(),
		},
		"reassembly": map[string]uint64{
			"delivered":          t.reassembler.Stats.Delivered,
			"delivered_bytes":    t.reassembler.Stats.DeliveredBytes,
			"duplicates_dropped": t.reassembler.Stats.DuplicatesDropped,
			"too_late_dropped":   t.reassembler.Stats.TooLateDropped,
			"overtaken":          t.reassembler.Stats.Overtaken,
			"gaps_abandoned":     t.reassembler.Stats.GapsAbandoned,
			"lost_estimate":      t.reassembler.Stats.LostEstimate,
			"stream_restarts":    t.reassembler.Stats.StreamRestarts,
			"implausible_seq":    t.reassembler.Stats.ImplausibleSeq,
			"reanchors":          t.reassembler.Stats.Reanchors,
		},
		"retransmit": map[string]uint64{
			"resent": t.retransmit.Stats.Resent, "expired": t.retransmit.Stats.Expired,
			"unanswerable": t.retransmit.Stats.Unanswerable,
			"refused":      t.retransmit.Stats.Refused,
		},
		"nacks": map[string]uint64{
			"nacks_sent": t.nacks.NacksSent, "abandoned": t.nacks.Abandoned,
			"repeated": t.nacks.Repeated,
			// reordered/capped are what make the #108 fix visible from
			// outside: reordered is skew absorbed for free, capped is a NACK
			// sent without proof because the wait ran out. Mirrors Python's
			// nacks.reordered / nacks.capped in the same stats dict.
			"reordered": t.nacks.Reordered, "capped": t.nacks.Capped,
			// Python refuses gaps past a ceiling and counts them; this tracker
			// takes every gap the reassembler admits, so it never drops one.
			"dropped":        0,
			"recovery_count": t.nacks.RecoveryCount, "recovery_total_ms": t.nacks.RecoveryTotalMs,
			"recovery_max_ms": t.nacks.RecoveryMaxMs,
		},
		"classifier": t.classifier.Stats(),
		"links":      len(t.links),
		"healthy":    healthy,
		"gap_depth":  t.reassembler.GapDepth(),
		"buffered":   t.reassembler.Buffered(),
		"loop_us":    float64(t.loopUS.Load()) / 100.0,
		"paths":      t.pathsSnapshotLocked(),
	}
}

func tenths(d time.Duration) float64 { return math.Round(d.Seconds()*10) / 10 }

// recoverySnapshotLocked reports the deadline in force, which without adaptive
// recovery is the configured one. Requires rxMu.
func (t *Transport) recoverySnapshotLocked() map[string]uint64 {
	out := map[string]uint64{
		"increases": 0, "decreases": 0,
		"reorder_deadline_ms": uint64(t.reassembler.reorderDeadline.Milliseconds()),
	}
	if t.recovery != nil {
		out["increases"], out["decreases"] = t.recovery.increases, t.recovery.decreases
	}
	return out
}

// pathsSnapshotLocked reports per-leg health. In-process, the agent asked for
// this a leg at a time (link_rx_age_s / link_rtt_ms); across the control socket
// it has to ride along with the counters or the agent cannot judge a leg at all.
//
// A leg never heard from reports NULL age, not zero. Zero reads as "heard from
// just now", which would keep a dead leg in the bond forever - the same class of
// lie as a leg reading UP on keepalives while delivering nothing.
//
// Weight and health come from the SCHEDULER, never from the link's endpoint:
// the scheduler is what actually selects paths, so anything else would report a
// number the datapath does not use. Requires t.linkMu.RLock.
func (t *Transport) pathsSnapshotLocked() map[string]map[string]any {
	now := time.Now()
	out := make(map[string]map[string]any, len(t.links))
	for id, l := range t.links {
		leg := map[string]any{
			"name":     l.ep.Name,
			"device":   l.ep.Device,
			"weight":   nil,
			"healthy":  nil,
			"rx_age_s": nil,
			"rtt_ms":   nil,
		}
		if ps, ok := t.scheduler.Path(id); ok {
			leg["healthy"] = ps.Healthy
			leg["weight"] = ps.Weight
		}
		if at, ok := t.linkRX[id]; ok {
			leg["rx_age_s"] = now.Sub(at).Seconds()
		}
		if rtt, ok := t.linkRTT[id]; ok {
			leg["rtt_ms"] = float64(rtt.Microseconds()) / 1000.0
		}
		out[strconv.Itoa(int(id))] = leg
	}
	return out
}
