package zippie

import (
	"bytes"
	"encoding/binary"
	"errors"
	"net"
	"testing"
	"time"
)

func legHealthy(t *testing.T, tr *Transport, id string) any {
	t.Helper()
	paths, ok := tr.StatsSnapshot()["paths"].(map[string]map[string]any)
	if !ok || paths[id] == nil {
		t.Fatalf("no path %s in the stats: %v", id, tr.StatsSnapshot()["paths"])
	}
	return paths[id]["healthy"]
}

// The iPhone releases its routes when no leg has had an answer for a while, and
// a phone that opens no page sends nothing but keepalives.
func TestHomeAnswersAKeepaliveToTheLegItCameFrom(t *testing.T) {
	t.Parallel()
	id, err := NewSealedIdentity(7, bytes.Repeat([]byte{7}, 32))
	if err != nil {
		t.Fatal(err)
	}
	ch, err := NewClientHome(regWith(t, id), 100, PacketHandlerFunc(func(uint32, []byte) {
		t.Error("a keepalive reached the TUN")
	}))
	if err != nil {
		t.Fatal(err)
	}
	from := &net.UDPAddr{IP: net.IPv4(198, 51, 100, 9), Port: 40000}
	probe := Frame{Flags: FlagKeepalive, PathID: 2, Seq: 41, Epoch: 5}

	for name, accept := range map[string]func() []Datagram{
		"Accept":         func() []Datagram { return ch.Accept(probe.PackAs(id), from) },
		"AcceptAddrPort": func() []Datagram { return ch.AcceptAddrPort(probe.PackAs(id), from.AddrPort()) },
	} {
		got := accept()
		if len(got) != 1 || got[0].To.String() != from.String() {
			t.Fatalf("%s: answers = %v, want one to %s", name, got, from)
		}
		f, err := UnpackAs(got[0].Wire, id)
		if err != nil {
			t.Fatalf("%s: %v", name, err)
		}
		if !f.IsKeepalive() || !f.IsKeepaliveReply() || f.PathID != 2 || f.Seq != 41 {
			t.Fatalf("%s: answer = %+v, want a reply to probe 41 on path 2", name, f)
		}
	}
	// None of this started a run or told home where the client is.
	if _, _, err := ch.Reply(7, []byte("x")); !errors.Is(err, ErrNoReturnPath) {
		t.Fatalf("a probe before any data moved the return path: %v", err)
	}
	// A reply is not answered, or two ends could answer each other for ever.
	reply := Frame{Flags: FlagKeepalive | FlagKeepaliveReply, PathID: 2, Seq: 42, Epoch: 5}
	if got := ch.Accept(reply.PackAs(id), from); len(got) != 0 {
		t.Fatalf("a reply was answered: %v", got)
	}
}

// A phone that opens no page sends no data. Its probes have to be answered from
// its first start on, and again when home has restarted and knows nothing of it.
func TestAnIdlePhoneIsAnsweredFromItsStartAndAfterARestartOfHome(t *testing.T) {
	t.Parallel()
	id, err := NewSealedIdentity(7, bytes.Repeat([]byte{7}, 32))
	if err != nil {
		t.Fatal(err)
	}
	discard := PacketHandlerFunc(func(uint32, []byte) {})
	newHome := func() *ClientHome {
		ch, err := NewClientHome(regWith(t, id), 100, discard)
		if err != nil {
			t.Fatal(err)
		}
		return ch
	}
	sock := freeUDP(t)
	at := sock.LocalAddr().(*net.UDPAddr)
	serveClientHome(t, newHome(), sock)
	phone := startPhone(t, id, at)

	waitFor := func(what string, healthy bool) {
		t.Helper()
		deadline := time.Now().Add(10 * time.Second)
		for legHealthy(t, phone, "1") != healthy {
			if time.Now().After(deadline) {
				t.Fatalf("%s: healthy is still %v", what, !healthy)
			}
			phone.SendKeepalives()
			time.Sleep(50 * time.Millisecond)
			phone.RestSilentLinks(300 * time.Millisecond)
		}
	}
	for end := time.Now().Add(time.Second); time.Now().Before(end); {
		phone.SendKeepalives()
		time.Sleep(50 * time.Millisecond)
		phone.RestSilentLinks(300 * time.Millisecond)
		if legHealthy(t, phone, "1") != true {
			t.Fatal("home does not answer a phone that has sent no data")
		}
	}

	sock.Close()
	waitFor("home is gone", false)
	again, err := net.ListenUDP("udp4", at)
	if err != nil {
		t.Fatal(err)
	}
	defer again.Close()
	serveClientHome(t, newHome(), again)
	waitFor("home is back", true)
}

// Behind a router that cannot reach home, the Wi-Fi leg is up and dead. Packets
// sprayed on it are lost, so the phone has to stop using it.
func TestAPhoneStopsUsingALegThatNeverAnswers(t *testing.T) {
	t.Parallel()
	id, err := NewSealedIdentity(7, bytes.Repeat([]byte{7}, 32))
	if err != nil {
		t.Fatal(err)
	}
	const packets = 200
	arrived := make(chan uint32, 2*packets)
	ch, err := NewClientHome(regWith(t, id), 100, PacketHandlerFunc(func(_ uint32, p []byte) {
		arrived <- binary.BigEndian.Uint32(p)
	}))
	if err != nil {
		t.Fatal(err)
	}
	sock := freeUDP(t)
	defer sock.Close()
	serveClientHome(t, ch, sock)
	phone := startPhone(t, id, sock.LocalAddr().(*net.UDPAddr))

	dead := freeUDP(t) // Listens and never answers.
	defer dead.Close()
	if err := phone.AddLink(LinkEndpoint{PathID: 2, Remote: dead.LocalAddr().(*net.UDPAddr), Weight: 100}); err != nil {
		t.Fatal(err)
	}

	const limit = 300 * time.Millisecond
	deadline := time.Now().Add(10 * time.Second)
	for legHealthy(t, phone, "2") != false {
		if time.Now().After(deadline) {
			t.Fatal("the dead leg still carries")
		}
		phone.SendKeepalives()
		time.Sleep(50 * time.Millisecond)
		phone.RestSilentLinks(limit)
	}
	if legHealthy(t, phone, "1") != true {
		t.Fatal("the leg that answers was taken out as well")
	}

	app := freeUDP(t)
	defer app.Close()
	seen := make(map[uint32]bool, packets)
	for i := uint32(0); i < packets; i++ {
		p := make([]byte, 1200) // Large enough to go on one leg only.
		binary.BigEndian.PutUint32(p, i)
		if _, err := app.WriteToUDP(p, phone.LocalAddr()); err != nil {
			t.Fatal(err)
		}
		select {
		case n := <-arrived:
			seen[n] = true
		case <-time.After(5 * time.Second):
			t.Fatalf("packet %d never arrived", i)
		}
	}
	if len(seen) != packets {
		t.Fatalf("%d of %d packets arrived", len(seen), packets)
	}
	// The dead leg got keepalives and none of the packets.
	buf := make([]byte, 2048)
	for {
		if err := dead.SetReadDeadline(time.Now().Add(100 * time.Millisecond)); err != nil {
			t.Fatal(err)
		}
		n, _, err := dead.ReadFromUDP(buf)
		if err != nil {
			break
		}
		if n >= 1200 {
			t.Fatal("a packet went out on the dead leg")
		}
	}
}
