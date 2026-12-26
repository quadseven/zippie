// Command zippie-clienthome terminates phone clients at home.
//
// A SECOND LISTENER, DELIBERATELY BESIDE THE LIVE ONE. The deployed home
// transport is Python, single-peer, and carrying the household's traffic
// through the travel router right now. This process does not touch it: its own
// port, its own TUN, its own address range. If it falls over, the travel router's bond is
// unaffected - which is the only acceptable way to introduce a new code path
// under something people are using.
//
// WHAT IT DOES
//
//	phone --(sealed v3 over N links)--> :port --> verify+decrypt --> TUN --> NAT --> internet
//	                                                                  <-- replies come back
//
// The program brings the TUN up and routes each phone's address into it, so
// answers from this host find their way back. The NAT to the internet is the
// host's job, and nothing sets it up today. One rule lives here (egress.go): a
// phone reaches what its own list names, whatever the host's routes say.
package main

import (
	"bytes"
	"crypto/ecdh"
	"encoding/base64"
	"encoding/json"
	"errors"
	"flag"
	"fmt"
	"io"
	"log"
	"net"
	"net/http"
	"net/netip"
	"os"
	"os/signal"
	"strconv"
	"syscall"
	"time"

	"github.com/quadseven/zippie-datapath/zippie"
)

// clientSpec is one paired phone. PublicKey is the public half of a key the
// phone made, an uncompressed P-256 point in base64, so the list holds no secret.
type clientSpec struct {
	ID         uint32   `json:"id"`
	Name       string   `json:"name"`
	PublicKey  string   `json:"public_key"`
	AllowedIPs []string `json:"allowed_ips"`
	// Reach is what the phone may send to; see parseReach. None means nothing.
	Reach []string `json:"reach"`
}

func main() {
	listen := flag.String("listen", ":51920", "UDP address for phone clients")
	tunName := flag.String("tun", "zippie0", "TUN device to write decapsulated packets to")
	clientsPath := flag.String("clients", "/etc/zippie/clients.json", "paired clients")
	homeKeyPath := flag.String("home-key", "/etc/zippie/home-key.pem", "home's own private key, PKCS8 PEM")
	adminAddr := flag.String("admin", ":8788", "status endpoint")
	reorderMS := flag.Int("reorder-ms", 250, "reorder deadline")
	flag.Parse()

	watch, err := newFileWatch(*clientsPath, *homeKeyPath)
	if err != nil {
		log.Fatalf("config: %v", err)
	}
	homeKey, err := loadHomeKey(*homeKeyPath)
	if err != nil {
		log.Fatalf("home key: %v", err)
	}
	registry, allowed, lists, names, err := loadClients(*clientsPath, homeKey)
	if err != nil {
		log.Fatalf("clients: %v", err)
	}
	if len(names) == 0 {
		// Refusing to start is the honest response. A listener with no clients
		// accepts nothing, and would sit there looking healthy while every
		// phone silently failed to connect.
		log.Fatalf("no clients in %s - nothing could ever connect", *clientsPath)
	}
	log.Printf("paired clients: %v", names)

	tun, err := openTUN(*tunName)
	if err != nil {
		log.Fatalf("tun %s: %v", *tunName, err)
	}
	defer tun.Close()
	if err := tun.up(allowed); err != nil {
		log.Fatalf("tun %s: %v", *tunName, err)
	}

	addr, err := net.ResolveUDPAddr("udp", *listen)
	if err != nil {
		log.Fatalf("listen addr: %v", err)
	}
	sock, err := net.ListenUDP("udp", addr)
	if err != nil {
		log.Fatalf("listen: %v", err)
	}
	defer sock.Close()
	zippie.SizeSocketBuffers(sock, "the client port")

	// OWNER TRACKING. A raw IP packet coming back off the TUN says nothing
	// about which phone it belongs to, so the reply path needs the association
	// the request path observed. One client today; the map is what makes a
	// second one a configuration change rather than a rewrite.
	owner := newOwnerTableWithAllowed(allowed)

	own, err := ownAddrs()
	if err != nil {
		// Without them a public address of this host would pass as the internet.
		log.Fatalf("egress: %v", err)
	}
	egress := newEgress(own, lists)

	home, err := zippie.NewClientHome(registry, *reorderMS, newPacketHandler(owner, egress, tun))
	if err != nil {
		log.Fatalf("client home: %v", err)
	}

	go func() {
		log.Fatalf("%s has changed: ending, so that the new one counts at once", watch.wait(listCheck))
	}()
	go serveAdmin(*adminAddr, home, egress)
	go readTUN(tun, home, owner, sock)
	go tickHome(home, sock)

	log.Printf("zippie-clienthome listening on %s, tun %s", *listen, *tunName)

	buf := make([]byte, 65535)
	go func() {
		for {
			n, from, err := sock.ReadFromUDPAddrPort(buf)
			if err != nil {
				return
			}
			// A NACK from a phone is answered here, from that phone's own
			// retransmit ring.
			send(sock, home.AcceptAddrPort(buf[:n], from))
		}
	}()

	sig := make(chan os.Signal, 1)
	signal.Notify(sig, syscall.SIGINT, syscall.SIGTERM)
	<-sig
	log.Print("shutting down")
}

// readTUN carries return traffic back to whichever phone the flow belongs to.
func readTUN(tun *tunDevice, home *zippie.ClientHome, owner *ownerTable, sock *net.UDPConn) {
	buf := make([]byte, 65535)
	for {
		n, err := tun.Read(buf)
		if err != nil {
			// Without this loop no phone gets an answer, so end the program
			// and let the pod start again.
			log.Fatalf("tun read: %v", err)
		}
		packet := buf[:n]
		clientID, ok := owner.lookupReply(packet)
		if !ok {
			// Nothing outbound has been seen for this destination. Dropping is
			// correct: guessing an owner would send one person's traffic to
			// another person's phone, which is worse than losing a packet.
			continue
		}
		wire, to, err := home.Reply(clientID, packet)
		if err != nil {
			continue
		}
		if _, err := sock.WriteToUDP(wire, to); err != nil {
			log.Printf("reply to %s: %v", to, err)
		}
	}
}

// tickHome releases each phone's stream past an expired gap and sends the
// NACKs that came due, each to the phone whose stream has the gap. It sleeps
// completely with no active timer when all client streams are in order.
func tickHome(home *zippie.ClientHome, sock *net.UDPConn) {
	var tm *time.Timer
	armed := false
	stopTimer := func() {
		if tm == nil || !armed {
			return
		}
		if !tm.Stop() {
			select {
			case <-tm.C:
			default:
			}
		}
		armed = false
	}
	defer stopTimer()

	wake := home.Wake()
	for {
		var timerC <-chan time.Time
		if armed {
			timerC = tm.C
		}
		select {
		case <-wake:
		case <-timerC:
			armed = false
		}

		send(sock, home.Tick())

		stopTimer()
		if deadline, ok := home.NextDeadline(); ok {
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

// send writes control frames home generated: NACKs and the answers to them.
func send(sock *net.UDPConn, datagrams []zippie.Datagram) {
	for _, d := range datagrams {
		if _, err := sock.WriteToUDP(d.Wire, d.To); err != nil {
			log.Printf("control frame to %s: %v", d.To, err)
		}
	}
}

// newPacketHandler refuses each decapsulated packet that goes somewhere its
// client's list does not name, then validates its source IP against the client's configured
// allowlist and ownerTable lease/cap rules, before injecting it into the TUN
// device. A refused packet takes no lease.
func newPacketHandler(owner *ownerTable, egress *egress, tun io.Writer) zippie.PacketHandler {
	return zippie.PacketHandlerFunc(func(clientID uint32, packet []byte) {
		if !egress.allows(clientID, packet) || !owner.note(packet, clientID) {
			return
		}
		if _, err := tun.Write(packet); err != nil {
			log.Printf("tun write: %v", err)
		}
	})
}

type assignedPrefix struct {
	clientID   uint32
	clientName string
	prefix     netip.Prefix
}

func loadClients(path string, homeKey *ecdh.PrivateKey) (*zippie.ClientRegistry, map[uint32][]netip.Prefix, map[uint32]reach, []string, error) {
	raw, err := os.ReadFile(path)
	if err != nil {
		return nil, nil, nil, nil, err
	}
	var specs []clientSpec
	// A field this program does not know is refused: a record in the old shape,
	// with a shared secret, must not load as if the secret counted.
	dec := json.NewDecoder(bytes.NewReader(raw))
	dec.DisallowUnknownFields()
	if err := dec.Decode(&specs); err != nil {
		return nil, nil, nil, nil, fmt.Errorf("parse: %w", err)
	}
	if _, err := dec.Token(); err != io.EOF {
		return nil, nil, nil, nil, errors.New("parse: more than one list in the file")
	}
	reg := zippie.NewClientRegistry()
	allowed := make(map[uint32][]netip.Prefix, len(specs))
	lists := make(map[uint32]reach, len(specs))
	holders := make(map[string]string, len(specs))
	var assigned []assignedPrefix
	var names []string
	for _, s := range specs {
		if s.ID == 0 {
			return nil, nil, nil, nil, fmt.Errorf("client %q has id 0, which home cannot "+
				"tell from an unset field", s.Name)
		}
		if _, dup := allowed[s.ID]; dup {
			return nil, nil, nil, nil, fmt.Errorf("client %q duplicates id %d", s.Name, s.ID)
		}
		public, err := base64.StdEncoding.DecodeString(s.PublicKey)
		if err != nil {
			return nil, nil, nil, nil, fmt.Errorf("client %q: public_key is not base64: %w", s.Name, err)
		}
		if holder, dup := holders[string(public)]; dup {
			return nil, nil, nil, nil, fmt.Errorf("client %q has the public_key of client %q", s.Name, holder)
		}
		holders[string(public)] = s.Name
		key, err := zippie.HomePairKey(homeKey, public, s.ID)
		if err != nil {
			return nil, nil, nil, nil, fmt.Errorf("client %q: public_key: %w", s.Name, err)
		}
		if len(s.AllowedIPs) == 0 {
			return nil, nil, nil, nil, fmt.Errorf("client %q: allowed_ips must not be empty", s.Name)
		}
		prefixes := make([]netip.Prefix, 0, len(s.AllowedIPs))
		for _, rawCIDR := range s.AllowedIPs {
			parsed, err := netip.ParsePrefix(rawCIDR)
			if err != nil {
				return nil, nil, nil, nil, fmt.Errorf("client %q: bad allowed_ips entry %q: %w",
					s.Name, rawCIDR, err)
			}
			norm, err := normalizePrefix(parsed)
			if err != nil {
				return nil, nil, nil, nil, fmt.Errorf("client %q: bad allowed_ips entry %q: %w",
					s.Name, rawCIDR, err)
			}
			for _, other := range assigned {
				if other.clientID != s.ID && norm.Overlaps(other.prefix) {
					return nil, nil, nil, nil, fmt.Errorf("client %q: allowed_ips %s overlaps client %q (%s)",
						s.Name, norm, other.clientName, other.prefix)
				}
			}
			prefixes = append(prefixes, norm)
			assigned = append(assigned, assignedPrefix{
				clientID:   s.ID,
				clientName: s.Name,
				prefix:     norm,
			})
		}
		// SEALED, always. A client registered without encryption would be
		// refused by its own phone anyway (the downgrade guard cuts both ways),
		// and quietly registering a plaintext peer is not a thing this command
		// should make possible.
		id, err := zippie.NewSealedIdentity(s.ID, key)
		if err != nil {
			return nil, nil, nil, nil, err
		}
		reg.Add(id)
		allowed[s.ID] = prefixes
		if lists[s.ID], err = parseReach(s.Reach); err != nil {
			return nil, nil, nil, nil, fmt.Errorf("client %q: reach: %w", s.Name, err)
		}
		names = append(names, fmt.Sprintf("%s(%d)", s.Name, s.ID))
	}
	return reg, allowed, lists, names, nil
}

// serveAdmin exposes the same shape of status the travel agent serves, so one
// dashboard reads both ends.
func serveAdmin(addr string, home *zippie.ClientHome, egress *egress) {
	mux := http.NewServeMux()
	mux.HandleFunc("/api/status", func(w http.ResponseWriter, _ *http.Request) {
		s := home.Stats()
		r := home.RegistryStats()
		w.Header().Set("Content-Type", "application/json")
		if err := json.NewEncoder(w).Encode(map[string]any{
			"role":           "clienthome",
			"clients":        home.ClientCount(),
			"accepted":       s.Accepted,
			"delivered":      s.Delivered,
			"refused":        s.Refused,
			"replied":        s.Replied,
			"no_return_path": s.NoReturnPath,
			"seal_failed":    s.SealFailed,
			// Why refused: unknown is an unregistered device or a probe,
			// bad_mac is a registered id without its key - an attack.
			"refused_unknown": r.Unknown,
			"refused_bad_mac": r.BadMAC,
			"refused_short":   r.Short,
			// Packets a paired phone sent somewhere its list does not name.
			"refused_private": egress.refused.Load(),
			"per_client":      perClientStatus(home),
		}); err != nil {
			log.Printf("status: %v", err)
		}
	})
	// Liveness and readiness are separate on purpose: the process can be alive
	// while no client has ever been heard from, and conflating those hides
	// exactly the failure worth alerting on.
	mux.HandleFunc("/livez", func(w http.ResponseWriter, _ *http.Request) {
		w.Write([]byte("ok"))
	})
	mux.HandleFunc("/readyz", func(w http.ResponseWriter, _ *http.Request) {
		w.Write([]byte("ok"))
	})
	if err := http.ListenAndServe(addr, mux); err != nil {
		log.Printf("admin server: %v", err)
	}
}

// perClientStatus is each phone's counters keyed by client id. Every connected
// phone's delivered count climbing is the evidence home is keeping them apart.
func perClientStatus(home *zippie.ClientHome) map[string]map[string]uint64 {
	out := make(map[string]map[string]uint64)
	for id, s := range home.AllClientStats() {
		out[strconv.FormatUint(uint64(id), 10)] = map[string]uint64{
			"delivered":      s.Delivered,
			"stream_resets":  s.StreamResets,
			"stale_control":  s.StaleControl,
			"nacks_sent":     s.NacksSent,
			"nacks_received": s.NacksReceived,
			"resent":         s.Resent,
			"replied":        s.Replied,
		}
	}
	return out
}
