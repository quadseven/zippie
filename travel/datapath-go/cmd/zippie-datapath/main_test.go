package main

import (
	"bufio"
	"encoding/binary"
	"encoding/json"
	"errors"
	"fmt"
	"net"
	"os"
	"os/exec"
	"path/filepath"
	"strconv"
	"strings"
	"testing"
	"time"

	"github.com/quadseven/zippie-datapath/zippie"
)

// The engine as the agent runs it: a real process, driven over its socket.

type engine struct {
	cmd    *exec.Cmd
	stdin  interface{ Close() error }
	socket string
	local  *net.UDPAddr
	exited chan error
}

func startEngine(t *testing.T, args ...string) *engine {
	t.Helper()
	// A unix socket path is limited to about 100 bytes, which t.TempDir can pass.
	dir, err := os.MkdirTemp("", "zd")
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { os.RemoveAll(dir) })
	binary := filepath.Join(dir, "zippie-datapath")
	if out, err := exec.Command("go", "build", "-o", binary, ".").CombinedOutput(); err != nil {
		t.Fatalf("build: %v\n%s", err, out)
	}
	free, err := net.ListenUDP("udp4", &net.UDPAddr{IP: net.IPv4(127, 0, 0, 1)})
	if err != nil {
		t.Fatal(err)
	}
	local := free.LocalAddr().(*net.UDPAddr)
	free.Close()
	e := &engine{socket: filepath.Join(dir, "c.sock"), local: local, exited: make(chan error, 1)}
	e.cmd = exec.Command(binary, append([]string{
		"-role", "travel", "-control-socket", e.socket, "-local-port", strconv.Itoa(local.Port),
	}, args...)...)
	if e.stdin, err = e.cmd.StdinPipe(); err != nil {
		t.Fatal(err)
	}
	if err := e.cmd.Start(); err != nil {
		t.Fatal(err)
	}
	go func() { e.exited <- e.cmd.Wait() }()
	t.Cleanup(func() { _ = e.cmd.Process.Kill() })
	return e
}

func (e *engine) ask(t *testing.T, req any) map[string]any {
	t.Helper()
	var conn net.Conn
	var err error
	for deadline := time.Now().Add(5 * time.Second); ; time.Sleep(10 * time.Millisecond) {
		if conn, err = net.Dial("unix", e.socket); err == nil {
			break
		}
		if time.Now().After(deadline) {
			t.Fatalf("the control socket never answered: %v", err)
		}
	}
	defer conn.Close()
	if err := json.NewEncoder(conn).Encode(req); err != nil {
		t.Fatal(err)
	}
	line, err := bufio.NewReader(conn).ReadBytes('\n')
	if err != nil {
		t.Fatal(err)
	}
	var out map[string]any
	if err := json.Unmarshal(line, &out); err != nil {
		t.Fatal(err)
	}
	return out
}

// An agent that is killed cannot stop its engine, and an engine left behind
// holds the port the next one needs.
func TestTheEngineStopsWhenItsParentGoesAway(t *testing.T) {
	e := startEngine(t, "-exit-on-stdin-close", "-stats-interval", "0")
	if got := e.ask(t, map[string]any{"cmd": "ping"}); got["ok"] != true {
		t.Fatalf("ping: %v", got)
	}
	if err := e.stdin.Close(); err != nil {
		t.Fatal(err)
	}
	select {
	case err := <-e.exited:
		if err != nil {
			t.Fatalf("the engine failed instead of stopping: %v", err)
		}
	case <-time.After(5 * time.Second):
		t.Fatal("the engine outlived its parent")
	}
	if _, err := os.Stat(e.socket); !errors.Is(err, os.ErrNotExist) {
		t.Fatalf("the socket is still there: %v", err)
	}
}

// An engine that outlives its agent must not outlive it for ever: nobody judges its
// legs any more, and it holds the port.
func TestTheEngineStopsWhenNoAgentSpeaksToIt(t *testing.T) {
	e := startEngine(t, "-exit-when-alone-for", "1s", "-stats-interval", "0")
	for until := time.Now().Add(2 * time.Second); time.Now().Before(until); time.Sleep(200 * time.Millisecond) {
		if got := e.ask(t, map[string]any{"cmd": "ping"}); got["ok"] != true {
			t.Fatalf("ping: %v", got)
		}
	}
	select {
	case err := <-e.exited:
		if err != nil {
			t.Fatalf("the engine failed instead of stopping: %v", err)
		}
	case <-time.After(5 * time.Second):
		t.Fatal("the engine runs on with no agent")
	}
	if _, err := os.Stat(e.socket); !errors.Is(err, os.ErrNotExist) {
		t.Fatalf("the socket is still there: %v", err)
	}
}

// The router has about 150 MB free, so the engine is given 32 MiB and must stay
// well under the 64 MiB at which the agent stops it. Both directions are pushed
// to their buffers' limits: a full retransmit ring, and a full reassembler
// behind a gap that never closes.
func TestTheEngineStaysSmallWithFullBuffers(t *testing.T) {
	if _, err := os.Stat("/proc/self/status"); err != nil {
		t.Skip("needs /proc to read the engine's memory")
	}
	e := startEngine(t, "-memory-limit-mib", "32", "-stats-interval", "0", "-reorder-deadline", "900ms")
	far, err := net.ListenUDP("udp4", &net.UDPAddr{IP: net.IPv4(127, 0, 0, 1)})
	if err != nil {
		t.Fatal(err)
	}
	defer far.Close()
	if got := e.ask(t, map[string]any{"cmd": "sync_links", "links": []zippie.LinkSpec{
		{PathID: 0, Name: "wan", Remote: far.LocalAddr().String(), Weight: 100, Healthy: true},
	}}); got["ok"] != true {
		t.Fatalf("sync: %v", got)
	}
	wg, err := net.DialUDP("udp4", nil, e.local)
	if err != nil {
		t.Fatal(err)
	}
	defer wg.Close()
	packet := make([]byte, 1420)
	packet[0] = 4
	if _, err := wg.Write(packet); err != nil {
		t.Fatal(err)
	}
	buf := make([]byte, 2048)
	if err := far.SetReadDeadline(time.Now().Add(5 * time.Second)); err != nil {
		t.Fatal(err)
	}
	_, engineLeg, err := far.ReadFromUDP(buf)
	if err != nil {
		t.Fatal(err)
	}

	const frames = 20000
	for i := 0; i < frames; i++ {
		binary.LittleEndian.PutUint64(packet[8:], uint64(i))
		if _, err := wg.Write(packet); err != nil {
			t.Fatal(err)
		}
		if i != 1 { // the gap
			f := zippie.Frame{Seq: uint64(i), PathID: 0, Epoch: 9, Payload: packet}
			if _, err := far.WriteToUDP(f.Pack(), engineLeg); err != nil {
				t.Fatal(err)
			}
		}
		if i%64 == 0 {
			time.Sleep(time.Millisecond) // a burst the socket buffers can hold
		}
	}
	stats := e.ask(t, map[string]any{"cmd": "stats"})["stats"].(map[string]any)["transport"].(map[string]any)
	if sent, received := stats["sent"].(float64), stats["received"].(float64); sent < frames/4 || received < frames/4 {
		t.Fatalf("the engine saw too little traffic to judge: sent %v, received %v", sent, received)
	}
	status, err := os.ReadFile(fmt.Sprintf("/proc/%d/status", e.cmd.Process.Pid))
	if err != nil {
		t.Fatal(err)
	}
	peak := 0
	for _, line := range strings.Split(string(status), "\n") {
		if rest, ok := strings.CutPrefix(line, "VmHWM:"); ok {
			if peak, err = strconv.Atoi(strings.Fields(rest)[0]); err != nil {
				t.Fatal(err)
			}
		}
	}
	t.Logf("peak resident memory: %d KiB", peak)
	if peak == 0 || peak > 48*1024 {
		t.Fatalf("peak resident memory %d KiB, want at most 48 MiB", peak)
	}
}

// Mid-rotation the home end may still sign with the retired key. The Python end
// reads it from <key file>.previous (auth.py), so this one has to as well.
func TestTheRetiredKeyIsReadBesideTheCurrentOne(t *testing.T) {
	path := filepath.Join(t.TempDir(), "bond.key")
	write := func(name, secret string, mode os.FileMode) {
		t.Helper()
		if err := os.WriteFile(name, []byte(secret), mode); err != nil {
			t.Fatal(err)
		}
	}
	current, retired := strings.Repeat("c", 44), strings.Repeat("r", 44)
	write(path, current, 0o600)
	old, err := zippie.NewBondIdentity(1, []byte(retired))
	if err != nil {
		t.Fatal(err)
	}
	wire := zippie.Frame{Seq: 1, Epoch: 2, Payload: []byte("x")}.PackAuth(old, zippie.AuthSign)

	ident, err := bondIdentity(path, 1)
	if err != nil {
		t.Fatalf("no retired key is the normal state: %v", err)
	}
	if _, err := zippie.UnpackAs(wire, ident); err == nil {
		t.Fatal("a frame under an unknown key was accepted")
	}
	write(path+".previous", retired, 0o600)
	if ident, err = bondIdentity(path, 1); err != nil {
		t.Fatal(err)
	}
	if _, err := zippie.UnpackAs(wire, ident); err != nil {
		t.Fatalf("a frame under the retired key was refused: %v", err)
	}
	if err := os.Chmod(path+".previous", 0o644); err != nil {
		t.Fatal(err)
	}
	if _, err := bondIdentity(path, 1); err == nil {
		t.Fatal("a retired key that others can read was accepted")
	}
}
