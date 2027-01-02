//go:build linux

package main

import (
	"bufio"
	"fmt"
	"net"
	"os"
	"os/exec"
	"path/filepath"
	"testing"

	"github.com/quadseven/zippie-datapath/zippie"
)

func sleeper(t *testing.T) zippie.Process {
	t.Helper()
	cmd := exec.Command("sleep", "60")
	if err := cmd.Start(); err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = cmd.Process.Kill(); _ = cmd.Wait() })
	p, err := zippie.FindProcess(cmd.Process.Pid)
	if err != nil {
		t.Fatal(err)
	}
	return p
}

// An engine whose control socket is not where the agent looks holds the port and hears
// nobody. So that is a failed hand-over, and the caller ends the newcomer.
func TestAHandOverWithoutTheSocketIsAFailure(t *testing.T) {
	dir := t.TempDir()
	for name, c := range map[string]struct {
		oldSocket string
		fails     bool
	}{
		"its place":     {filepath.Join(dir, "datapath.sock"), false},
		"no such place": {filepath.Join(dir, "gone", "datapath.sock"), true},
	} {
		t.Run(name, func(t *testing.T) {
			old, neu := sleeper(t), sleeper(t)
			record := filepath.Join(t.TempDir(), "datapath.engine")
			text := fmt.Sprintf("%d %s 1 1\n{}\n0\n", old.PID, old.Born)
			if err := os.WriteFile(record, []byte(text), 0o600); err != nil {
				t.Fatal(err)
			}
			newSocket := filepath.Join(t.TempDir(), "new.sock")
			ln, err := net.Listen("unix", newSocket)
			if err != nil {
				t.Fatal(err)
			}
			defer ln.Close()
			go func() { // the newcomer agrees to stand alone
				if conn, err := ln.Accept(); err == nil {
					_, _ = bufio.NewReader(conn).ReadString('\n')
					fmt.Fprintln(conn, `{"ok":true}`)
					conn.Close()
				}
			}()
			if err := handOver(c.oldSocket, newSocket, record, old, neu.PID, "aa"); (err != nil) != c.fails {
				t.Fatalf("error %v", err)
			}
			if old.Alive() {
				t.Error("the old engine still runs")
			}
		})
	}
}
