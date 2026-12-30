package mobile

import (
	"errors"
	"fmt"
	"net"
	"os"
	"sync"
	"syscall"
)

// largestPacket is the most an IPv4 packet can hold, so no read is cut short.
const largestPacket = 65535

// bridge carries packets between the phone's tunnel and the datapath's loopback
// socket. That is the socket the router's WireGuard and the iPhone's tunnel use,
// so Android runs the same code path as both.
type bridge struct {
	tunnel *os.File
	engine *net.UDPConn
	wg     sync.WaitGroup
}

// newBridge works on a copy of fd. The caller keeps its own and closes it.
func newBridge(fd, port int) (*bridge, error) {
	own, err := syscall.Dup(fd)
	if err != nil {
		return nil, fmt.Errorf("tunnel descriptor %d: %w", fd, err)
	}
	syscall.CloseOnExec(own)
	// Only a non-blocking descriptor goes to Go's poller, and only there does a
	// Close end a read that waits.
	if err := syscall.SetNonblock(own, true); err != nil {
		syscall.Close(own)
		return nil, fmt.Errorf("tunnel descriptor %d: %w", fd, err)
	}
	tunnel := os.NewFile(uintptr(own), "tunnel")
	engine, err := net.DialUDP("udp4", nil, &net.UDPAddr{IP: net.IPv4(127, 0, 0, 1), Port: port})
	if err != nil {
		tunnel.Close()
		return nil, err
	}
	b := &bridge{tunnel: tunnel, engine: engine}
	b.wg.Add(2)
	go b.carry(tunnel.Read, engine.Write)
	go b.carry(engine.Read, tunnel.Write)
	return b, nil
}

// carry moves one packet at a time until its source is closed. A packet that
// cannot be written is lost, as on any network; it must not end the tunnel.
func (b *bridge) carry(read, write func([]byte) (int, error)) {
	defer b.wg.Done()
	buf := make([]byte, largestPacket)
	for {
		n, err := read(buf)
		if n > 0 {
			_, _ = write(buf[:n])
		}
		if errors.Is(err, syscall.ECONNREFUSED) {
			continue // the answer to an earlier write, not the end of the socket
		}
		if err != nil {
			return
		}
	}
}

func (b *bridge) close() {
	b.tunnel.Close()
	b.engine.Close()
	b.wg.Wait()
}

// AttachTunnel joins the descriptor of the phone's VPN tunnel to the datapath.
// The client works on a copy, so the app still closes its own after Stop.
//
// It refuses a client that is not sealed: the packets are the phone's own, and
// they would cross foreign networks in the clear.
func (c *Client) AttachTunnel(fd int) error {
	c.mu.Lock()
	defer c.mu.Unlock()
	switch {
	case !c.sealed:
		return errors.New("a tunnel needs a paired client")
	case !c.started:
		return errors.New("start the client before its tunnel")
	case c.tunnel != nil:
		return errors.New("the client has a tunnel already")
	}
	b, err := newBridge(fd, c.transport.LocalAddr().Port)
	if err != nil {
		return err
	}
	c.transport.ServeOnly(b.engine.LocalAddr().(*net.UDPAddr))
	c.tunnel = b
	return nil
}

// SetTunnelPort is for an app that moves its tunnel's packets itself, as the
// iPhone does: from now on the datapath serves only the app's own socket, on
// this port of 127.0.0.1. AttachTunnel does the same by itself.
func (c *Client) SetTunnelPort(port int) {
	c.mu.Lock()
	defer c.mu.Unlock()
	c.transport.ServeOnly(&net.UDPAddr{IP: net.IPv4(127, 0, 0, 1), Port: port})
}
