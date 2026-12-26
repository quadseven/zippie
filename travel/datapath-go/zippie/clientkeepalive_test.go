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

	// waitForAnswer probes until an answer has just come in on the only leg.
	waitForAnswer := func(what string) {
		t.Helper()
		began := time.Now()
		for time.Since(began) < 10*time.Second {
			phone.SendKeepalives()
			time.Sleep(50 * time.Millisecond)
			leg := phone.StatsSnapshot()["paths"].(map[string]map[string]any)["1"]
			// A new leg starts with a fresh rx_age_s, so the age has to be less
			// than the time waited, and a round trip needs an answer.
			age, ok := leg["rx_age_s"].(float64)
			if ok && leg["rtt_ms"] != nil && age < time.Since(began).Seconds() {
				return
			}
		}
		t.Fatalf("%s: home does not answer a phone that has sent no data", what)
	}
	waitForAnswer("first start")

	sock.Close()
	for i := 0; i < 20; i++ { // A second without home, longer than the limit.
		phone.SendKeepalives()
		time.Sleep(50 * time.Millisecond)
		phone.RestSilentLinks(300 * time.Millisecond)
	}
	again, err := net.ListenUDP("udp4", at)
	if err != nil {
		t.Fatal(err)
	}
	defer again.Close()
	serveClientHome(t, newHome(), again)
	waitForAnswer("after a restart of home")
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

// A leg can carry packets to home and lose every answer. Home hears it as well
// as any other, and must not send the replies there.
func TestALegThatLosesEveryAnswerDoesNotGetTheReplies(t *testing.T) {
	t.Parallel()
	id, err := NewSealedIdentity(7, bytes.Repeat([]byte{7}, 32))
	if err != nil {
		t.Fatal(err)
	}
	ch, err := NewClientHome(regWith(t, id), 100, PacketHandlerFunc(func(uint32, []byte) {}))
	if err != nil {
		t.Fatal(err)
	}
	sock := freeUDP(t)
	defer sock.Close()
	home := sock.LocalAddr().(*net.UDPAddr)
	serveClientHome(t, ch, sock)
	phone := startPhone(t, id, home)

	// The bad leg: forwards to home, and drops what comes back.
	oneWay := freeUDP(t)
	defer oneWay.Close()
	out, err := net.DialUDP("udp4", nil, home)
	if err != nil {
		t.Fatal(err)
	}
	defer out.Close()
	heard := make(chan struct{}, 1024)
	go func() {
		buf := make([]byte, 65535)
		for {
			n, _, err := oneWay.ReadFromUDP(buf)
			if err != nil {
				return
			}
			out.Write(buf[:n])
			select {
			case heard <- struct{}{}:
			default:
			}
		}
	}()
	if err := phone.AddLink(LinkEndpoint{PathID: 2, Remote: oneWay.LocalAddr().(*net.UDPAddr), Weight: 100}); err != nil {
		t.Fatal(err)
	}

	app := freeUDP(t)
	defer app.Close()
	if _, err := app.WriteToUDP([]byte("starts the run"), phone.LocalAddr()); err != nil {
		t.Fatal(err)
	}
	probe := func(rounds int) {
		for i := 0; i < rounds; i++ {
			phone.SendKeepalives()
			time.Sleep(20 * time.Millisecond)
		}
	}
	probe(10) // Enough for the good leg to be measured and to say so.
	for len(heard) > 0 {
		<-heard
	}

	bad := out.LocalAddr().String()
	for i := 0; i < 50; i++ {
		probe(1)
		_, to, err := ch.Reply(7, []byte("a reply"))
		if err != nil {
			t.Fatal(err)
		}
		if to.String() == bad {
			t.Fatalf("reply %d went to the leg that loses every answer", i)
		}
	}
	if len(heard) == 0 {
		t.Fatal("home heard nothing on the bad leg, so this proved nothing")
	}
}

func TestTheReturnPathFollowsTheLegsThePhoneConfirms(t *testing.T) {
	t.Parallel()
	id, err := NewSealedIdentity(7, bytes.Repeat([]byte{7}, 32))
	if err != nil {
		t.Fatal(err)
	}
	ch, err := NewClientHome(regWith(t, id), 100, PacketHandlerFunc(func(uint32, []byte) {}))
	if err != nil {
		t.Fatal(err)
	}
	now := time.Now()
	ch.home.now = func() time.Time { return now }
	addr := func(port int) *net.UDPAddr { return &net.UDPAddr{IP: net.IPv4(198, 51, 100, 9), Port: port} }
	var seq uint64
	data := func(path uint8, epoch uint32, port int) {
		ch.Accept(Frame{PathID: path, Seq: seq, Epoch: epoch, Payload: []byte("x")}.PackAs(id), addr(port))
		seq++
	}
	// A probe carries the round trip the phone measured on that leg, which it
	// has only after an answer (probePayloadLocked).
	probe := func(path uint8, epoch uint32, port int, answered bool) {
		f := Frame{Flags: FlagKeepalive, PathID: path, Epoch: epoch}
		if answered {
			f.Payload = []byte{0, 30}
		}
		ch.Accept(f.PackAs(id), addr(port))
	}
	want := func(what string, port int) {
		t.Helper()
		_, to, err := ch.Reply(7, []byte("r"))
		if err != nil || to.Port != port {
			t.Fatalf("%s: reply to %v (%v), want port %d", what, to, err, port)
		}
	}

	data(1, 5, 1001)
	want("the first leg heard, before anything is confirmed", 1001)
	data(2, 5, 1002)
	want("no leg confirmed: the last one heard, as an older phone needs", 1002)
	probe(1, 5, 1001, true)
	want("the first confirmed leg", 1001)
	data(2, 5, 1002)
	probe(2, 5, 1002, false)
	want("an unconfirmed leg beside a confirmed one", 1001)
	data(1, 5, 1011)
	want("the same leg from a new address", 1011)
	probe(2, 5, 1002, true)
	want("a second confirmed leg", 1002)
	data(1, 5, 1011)
	want("back to the first, still confirmed", 1011)

	now = now.Add(confirmedFor + time.Second)
	data(2, 5, 1002)
	want("the confirmed leg went quiet: any leg is better than none", 1002)

	probe(1, 5, 1011, true)
	data(2, 6, 1003)
	want("a new run of the phone starts without old confirmations", 1003)

	// A probe left over from the old run confirms nothing in the new one.
	probe(1, 5, 1011, true)
	want("a late probe of the old run", 1003)
	data(1, 6, 1021)
	want("no leg confirmed in the new run: the last one heard", 1021)
	data(2, 6, 1003)
	want("and leg 1 has no word from the old run to hold on to", 1003)
}

// An older home answers no probe. The phone then knows nothing about any leg,
// and must go on using them all.
func TestAPhoneKeepsItsLegsWhenHomeAnswersNoProbe(t *testing.T) {
	t.Parallel()
	id, err := NewSealedIdentity(7, bytes.Repeat([]byte{7}, 32))
	if err != nil {
		t.Fatal(err)
	}
	silent := freeUDP(t)
	defer silent.Close()
	phone := startPhone(t, id, silent.LocalAddr().(*net.UDPAddr))
	if err := phone.AddLink(LinkEndpoint{PathID: 2, Remote: silent.LocalAddr().(*net.UDPAddr), Weight: 100}); err != nil {
		t.Fatal(err)
	}
	for i := 0; i < 5; i++ {
		phone.SendKeepalives()
		time.Sleep(20 * time.Millisecond)
		phone.RestSilentLinks(10 * time.Millisecond)
	}
	for _, leg := range []string{"1", "2"} {
		if legHealthy(t, phone, leg) != true {
			t.Fatalf("leg %s was taken out though no leg does better", leg)
		}
	}
	app := freeUDP(t)
	defer app.Close()
	if _, err := app.WriteToUDP(make([]byte, 1200), phone.LocalAddr()); err != nil {
		t.Fatal(err)
	}
	buf := make([]byte, 2048)
	if err := silent.SetReadDeadline(time.Now().Add(5 * time.Second)); err != nil {
		t.Fatal(err)
	}
	for {
		n, _, err := silent.ReadFromUDP(buf)
		if err != nil {
			t.Fatalf("the first packet after the silence never left: %v", err)
		}
		if n >= 1200 {
			return
		}
	}
}

// A send error takes a leg out as well (sendOn). With the others already out,
// nothing would be left to carry the packet that an older home does answer.
func TestAPhoneAlwaysHasALegToSendOn(t *testing.T) {
	t.Parallel()
	id, err := NewSealedIdentity(7, bytes.Repeat([]byte{7}, 32))
	if err != nil {
		t.Fatal(err)
	}
	silent := freeUDP(t)
	defer silent.Close()
	phone := startPhone(t, id, silent.LocalAddr().(*net.UDPAddr))
	if err := phone.AddLink(LinkEndpoint{PathID: 2, Remote: silent.LocalAddr().(*net.UDPAddr), Weight: 100}); err != nil {
		t.Fatal(err)
	}
	out := func() {
		phone.SetLinkHealth(1, false)
		phone.SetLinkHealth(2, false)
	}
	for _, c := range []struct {
		name  string
		limit time.Duration
	}{
		{"while the legs still count as heard", time.Hour},
		{"after the silence", 0},
	} {
		out()
		time.Sleep(time.Millisecond)
		phone.RestSilentLinks(c.limit)
		for _, leg := range []string{"1", "2"} {
			if legHealthy(t, phone, leg) != true {
				t.Errorf("%s: leg %s stays out though no leg is in", c.name, leg)
			}
		}
	}
}

// Home trusts a probe that carries a round trip. After a silence on every leg
// the old figure says nothing any more.
func TestASilentPhoneStopsVouchingForItsLegs(t *testing.T) {
	t.Parallel()
	id, err := NewSealedIdentity(7, bytes.Repeat([]byte{7}, 32))
	if err != nil {
		t.Fatal(err)
	}
	ch, err := NewClientHome(regWith(t, id), 100, PacketHandlerFunc(func(uint32, []byte) {}))
	if err != nil {
		t.Fatal(err)
	}
	sock := freeUDP(t)
	serveClientHome(t, ch, sock)
	phone := startPhone(t, id, sock.LocalAddr().(*net.UDPAddr))
	rtt := func() any { return phone.StatsSnapshot()["paths"].(map[string]map[string]any)["1"]["rtt_ms"] }
	for deadline := time.Now().Add(5 * time.Second); rtt() == nil; {
		if time.Now().After(deadline) {
			t.Fatal("the leg was never measured")
		}
		phone.SendKeepalives()
		time.Sleep(20 * time.Millisecond)
	}
	sock.Close()
	time.Sleep(50 * time.Millisecond)
	phone.RestSilentLinks(20 * time.Millisecond)
	if got := rtt(); got != nil {
		t.Fatalf("a leg silent past the limit still vouches with %v ms", got)
	}
}
