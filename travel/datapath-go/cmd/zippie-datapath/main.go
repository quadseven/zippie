// Command zippie-datapath runs the per-packet datapath, in either role.
//
// It is DELIBERATELY only the datapath. Config parsing, policy, wifi joining,
// leg probing and telemetry stay in the Python agent, which supervises this
// binary. That split is the point: the packet path needs raw speed and almost
// never changes, while the control plane changes constantly and benefits from
// being easy to edit. Rewriting the control plane in Go would trade the thing
// Python is good at for a speed-up on code that runs once a second.
//
// In the TRAVEL role the binary starts with no links at all and waits for the
// agent to supply them over the control socket. That is not a missing feature:
// leg membership is the agent's to own, and a datapath that invented its own
// legs would fight the agent for the one piece of state they both touch.
package main

import (
	"encoding/json"
	"errors"
	"flag"
	"fmt"
	"io"
	"log"
	"net"
	"os"
	"os/signal"
	"runtime"
	"runtime/debug"
	"syscall"
	"time"

	"github.com/quadseven/zippie-datapath/zippie"
)

// commit is the tree this program was built from, set by the deploy's build
// (scripts/lib/ship-engine.sh).
var commit = "unknown"

// main stays on the thread the process began with: see zippie.OutliveParent.
func init() { runtime.LockOSThread() }

func main() {
	version := flag.Bool("version", false, "print the commit this program was built from, and exit")
	role := flag.String("role", "home", "home or travel")
	listen := flag.Int("listen-port", 51901, "home: port to bind; this is the REDIRECT TARGET, not the public port")
	local := flag.Int("local-port", 0, "loopback socket facing the local wg endpoint (default 51831 home, 51830 travel)")
	wgPort := flag.Int("wg-server-port", 51820, "home: where decoded datagrams are delivered")
	wanDev := flag.String("wan-device", "", "home: SO_BINDTODEVICE target for the listening link")
	reorder := flag.Duration("reorder-deadline", 0, "how long to hold a gap (default 250ms)")
	statsEvery := flag.Duration("stats-interval", 60*time.Second, "how often to log counters; 0 never does")
	control := flag.String("control-socket", "", "travel: unix socket the agent drives links through")
	// THE ROLLOUT KNOB (infra#2172). Default off, so deploying this binary
	// changes nothing until somebody deliberately moves a rung, at one end at
	// a time. See auth.go for the ladder and the one rule that governs it.
	authLevel := flag.String("auth", "off",
		"header MAC rung: off, observe (accept both, send v2), sign (send v3, accept both), require (v3 only)")
	authKeyFile := flag.String("auth-key-file", "",
		"file holding the shared secret the MAC key is derived from, mode 0600 "+
			"(the WireGuard preshared key is the intended source). Required above -auth=off")
	authPeerID := flag.Uint("auth-peer-id", 1,
		"the wire-v3 peer id both ends of this bond put on the frame; must match at both ends")
	maxReorder := flag.Duration("max-reorder-deadline", 0,
		"travel: how far adaptive recovery may widen -reorder-deadline (default: derived from it)")
	overtake := flag.Int("overtake-max-bytes", 0,
		"hand a packet up to this size to the tunnel at once, whatever is still missing before it; 0 holds every packet")
	deliverAtOnce := flag.Bool("deliver-at-once-on-one-leg", false,
		"travel: while exactly one leg carries, hand every packet up at once and keep only a marker; the home role refuses it")
	firstKbps := flag.Int("first-max-kbps", 0,
		"travel: let packets marked ECT(1) go first, up to this rate; 0 ignores the mark")
	takeover := flag.Duration("takeover-after", 0,
		"travel: let a reserve leg carry when nothing has come back for this long; 0 leaves it to the agent")
	duplicate := zippie.DefaultClassifierConfig()
	flag.BoolVar(&duplicate.DuplicateEnabled, "duplicate", duplicate.DuplicateEnabled, "travel: duplicate small packets")
	flag.IntVar(&duplicate.DuplicateMaxBytes, "duplicate-max-bytes", duplicate.DuplicateMaxBytes,
		"travel: the largest packet that counts as small")
	flag.BoolVar(&duplicate.DuplicateAll, "duplicate-all", duplicate.DuplicateAll, "travel: duplicate every packet")
	fanout := flag.Int("duplicate-fanout", 2, "travel: how many legs a duplicate goes on")
	duplicateLoss := flag.Float64("adaptive-duplicate-loss-pct", 10,
		"travel: duplicate on every leg while all of them lose more than this; 0 never does")
	memoryLimit := flag.Int64("memory-limit-mib", 0, "soft limit on this process's memory; 0 sets none")
	exitOnStdinClose := flag.Bool("exit-on-stdin-close", false,
		"stop when standard input closes, which is how the engine notices that its agent has died")
	aloneFor := flag.Duration("exit-when-alone-for", 0,
		"travel: stop when no agent has used the control socket for this long; 0 never does")
	join := flag.String("join", "",
		"open every port beside the engine that already holds it, as its successor of this colour: even or odd")
	flag.Parse()
	if *version {
		fmt.Printf("zippie-datapath %s %s/%s\n", commit, runtime.GOOS, runtime.GOARCH)
		return
	}
	if *memoryLimit > 0 {
		debug.SetMemoryLimit(*memoryLimit << 20)
	}

	// NO FLAG CARRIES THE KEY ITSELF, only a path to it: a secret on the
	// command line is visible in /proc/<pid>/cmdline and in ps to every user
	// on the box, and the router runs more than one process as root.
	auth, err := zippie.ParseAuthLevel(*authLevel)
	if err != nil {
		log.Fatalf("-auth: %v", err)
	}
	var ident *zippie.Identity
	if auth != zippie.AuthOff {
		if *authKeyFile == "" {
			log.Fatalf("-auth=%s needs -auth-key-file: a rung above off with no key "+
				"would authenticate nothing while reporting that it does", auth)
		}
		// Checked rather than truncated, and written so it is correct on a
		// 32-bit target too: the router is aarch64 but this binary is
		// cross-compiled for other GL hardware, and a silently wrapped peer id
		// would mismatch the far end with no way to see why.
		if *authPeerID == 0 || *authPeerID != uint(uint32(*authPeerID)) {
			log.Fatalf("-auth-peer-id must be between 1 and 4294967295, not %d", *authPeerID)
		}
		if ident, err = bondIdentity(*authKeyFile, uint32(*authPeerID)); err != nil {
			// FATAL, not a fallback to off. Silently dropping to
			// unauthenticated because a file was unreadable is precisely the
			// failure this whole change exists to remove.
			log.Fatalf("auth key: %v", err)
		}
	}

	colour, err := zippie.ParseColour(*join)
	if err != nil {
		log.Fatalf("-join: %v", err)
	}
	var t *zippie.Transport
	switch *role {
	case "home":
		cfg := zippie.DefaultHomeConfig()
		cfg.Listen = &net.UDPAddr{IP: net.IPv4zero, Port: *listen}
		if *local != 0 {
			cfg.Local = &net.UDPAddr{IP: net.IPv4(127, 0, 0, 1), Port: *local}
		}
		cfg.WGServer = &net.UDPAddr{IP: net.IPv4(127, 0, 0, 1), Port: *wgPort}
		cfg.WANDevice = *wanDev
		if *reorder != 0 {
			cfg.ReorderDeadline = *reorder
		}
		cfg.Identity, cfg.Auth = ident, auth
		cfg.OvertakeMaxBytes = *overtake
		cfg.Join = colour
		cfg.DeliverAtOnceOnOneLeg = *deliverAtOnce
		t, err = zippie.NewHome(cfg)
	case "travel":
		if *control == "" {
			log.Fatal("travel role needs -control-socket: with no control interface it can never be given a leg")
		}
		cfg := zippie.DefaultTravelConfig()
		if *local != 0 {
			cfg.Local = &net.UDPAddr{IP: net.IPv4(127, 0, 0, 1), Port: *local}
		}
		if *reorder != 0 {
			cfg.ReorderDeadline = *reorder
		}
		cfg.Identity, cfg.Auth = ident, auth
		cfg.Classifier = duplicate
		cfg.TakeoverAfter = *takeover
		cfg.FirstMaxKbps = *firstKbps
		cfg.OvertakeMaxBytes = *overtake
		cfg.Join = colour
		cfg.DeliverAtOnceOnOneLeg = *deliverAtOnce
		cfg.AdaptiveRecovery, cfg.MaxReorderDeadline = true, *maxReorder
		cfg.DuplicateFanout, cfg.DuplicateLossPct = *fanout, *duplicateLoss
		t, err = zippie.NewTravel(cfg)
	default:
		log.Fatalf("role %q is not a role; want home or travel", *role)
	}
	if err != nil {
		log.Fatalf("%s transport failed to start: %v", *role, err)
	}

	// The control socket is what makes the travel role usable at all - without
	// it the process has no links and no way to be given any.
	var srv *zippie.ControlServer
	if *control != "" {
		srv, err = zippie.NewControlServer(t, *control, *role)
		if err != nil {
			t.Close()
			log.Fatalf("control socket: %v", err)
		}
		go srv.Serve()
		log.Printf("control socket listening on %s", *control)
	}

	// One line a minute, unconditionally. This end had no periodic visibility
	// at all, and the night that cost was reconstructed from WireGuard byte
	// counters and hand-inserted iptables counting rules.
	if *statsEvery > 0 {
		go logStats(t, *statsEvery)
	}

	sig := make(chan os.Signal, 1)
	signal.Notify(sig, syscall.SIGINT, syscall.SIGTERM)
	stdinClosed := make(chan struct{})
	var released <-chan struct{} // never, without a control socket
	if srv != nil {
		released = srv.Released()
	}
	if *exitOnStdinClose {
		go func() {
			// Nothing is ever sent, so any end of the read is the parent's.
			if _, err := io.Copy(io.Discard, os.Stdin); err != nil {
				log.Printf("standard input: %v", err)
			}
			select {
			case <-released: // the judge that started this engine has let it go
			default:
				close(stdinClosed)
			}
		}()
	}
	alone := make(chan struct{})
	if *aloneFor > 0 && srv != nil {
		go func() {
			// An agent that restarts finds this engine and takes it over. One that
			// never comes back must not leave it running with legs nobody judges.
			for srv.SilentFor() < *aloneFor {
				time.Sleep(*aloneFor / 10)
			}
			log.Printf("no agent for %s", *aloneFor)
			close(alone)
		}()
	}
	go func() {
		select {
		case <-sig:
		case <-stdinClosed:
		case <-alone:
		}
		log.Print("shutting down")
		if srv != nil {
			srv.Close() // unlink the socket, so the next run does not find a stale one
		}
		t.Close()
	}()

	log.Printf("%s datapath running", *role)
	ended := make(chan struct{})
	go func() {
		t.Run()
		close(ended)
	}()
	select {
	case <-ended:
		return
	case <-released:
	}
	if err := zippie.OutliveParent(); err != nil {
		log.Printf("this engine still ends with its parent: %v", err)
	}
	<-ended
}

func logStats(t *zippie.Transport, every time.Duration) {
	tk := time.NewTicker(every)
	defer tk.Stop()
	for range tk.C {
		b, err := json.Marshal(t.StatsSnapshot())
		if err != nil {
			log.Printf("stats: %v", err)
			continue
		}
		log.Printf("stats %s", b)
	}
}

// previousKeySuffix names the retired key, which exists only during a rotation
// and which this end then still accepts. PREVIOUS_KEY_SUFFIX in auth.py.
const previousKeySuffix = ".previous"

// bondIdentity reads the key, and the retired one beside it if there is one. No
// secret is held beyond this call: only derived keys are, inside the identity,
// and nothing prints either.
func bondIdentity(keyFile string, peerID uint32) (*zippie.Identity, error) {
	secret, err := zippie.LoadBondSecret(keyFile)
	if err != nil {
		return nil, err
	}
	defer clear(secret)
	ident, err := zippie.NewBondIdentity(peerID, secret)
	if err != nil {
		return nil, err
	}
	retired, err := zippie.LoadBondSecret(keyFile + previousKeySuffix)
	if errors.Is(err, os.ErrNotExist) {
		return ident, nil
	}
	if err != nil {
		return nil, fmt.Errorf("retired key: %w", err)
	}
	defer clear(retired)
	key, err := zippie.DeriveBondKey(retired)
	if err != nil {
		return nil, fmt.Errorf("retired key: %w", err)
	}
	return ident.WithPreviousKey(key), nil
}
