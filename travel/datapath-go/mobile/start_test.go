package mobile

import (
	"net"
	"testing"
	"time"
)

// The iPhone's tunnel starts the datapath and then opens its own socket to it,
// in one function. A Start that does not return leaves the tunnel "connecting"
// for ever, and no packet moves.
func TestStartReturnsAndTheDatapathCarries(t *testing.T) {
	home, err := net.ListenUDP("udp4", &net.UDPAddr{IP: net.IPv4(127, 0, 0, 1)})
	if err != nil {
		t.Fatal(err)
	}
	defer home.Close()
	c, err := NewClient(`{"client_id": 7, "key_hex": "000102030405060708090a0b0c0d0e0f"}`)
	if err != nil {
		t.Fatal(err)
	}
	if err := c.AddLink(1, "a", "", home.LocalAddr().String(), 1); err != nil {
		t.Fatal(err)
	}

	started := make(chan struct{})
	go func() { c.Start(); c.Start(); close(started) }()
	select {
	case <-started:
	case <-time.After(5 * time.Second):
		t.Fatal("Start did not return")
	}

	phone, err := net.DialUDP("udp4", nil, &net.UDPAddr{IP: net.IPv4(127, 0, 0, 1), Port: c.LocalPort()})
	if err != nil {
		t.Fatal(err)
	}
	defer phone.Close()
	if _, err := phone.Write([]byte("a packet")); err != nil {
		t.Fatal(err)
	}
	if err := home.SetReadDeadline(time.Now().Add(5 * time.Second)); err != nil {
		t.Fatal(err)
	}
	if n, _, err := home.ReadFromUDP(make([]byte, 2048)); err != nil || n == 0 {
		t.Fatalf("home heard nothing from a started client: %d bytes, %v", n, err)
	}

	stopped := make(chan struct{})
	go func() { c.Stop(); close(stopped) }()
	select {
	case <-stopped:
	case <-time.After(5 * time.Second):
		t.Fatal("Stop did not return")
	}
}
