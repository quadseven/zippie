package zippie

import (
	"crypto/sha256"
	"encoding/json"
	"fmt"
	"io"
	"os"
	"strconv"
	"strings"
	"syscall"
	"time"
)

// After a pass the newcomer becomes the agent's engine (#801). The agent keeps a record
// of its engine, three lines that go_datapath.py writes: the engine's number and start
// time, then the agent's; how the engine was started; how many takeovers went unproven.
// The judge writes the newcomer into it BEFORE the old engine ends. So whoever reads it,
// the agent, the next agent or the stop of the service, finds the engine that carries.

// Process is a process that is not ours. The kernel gives a number out again, so the
// start time belongs to it.
type Process struct {
	PID  int
	Born string
}

func FindProcess(pid int) (Process, error) {
	raw, err := os.ReadFile(fmt.Sprintf("/proc/%d/stat", pid))
	if err != nil {
		return Process{}, err
	}
	// Counted behind the name, which may hold blanks: the state, then field 22.
	text := string(raw)
	words := strings.Fields(text[strings.LastIndexByte(text, ')')+1:])
	if len(words) < 20 || words[0] == "Z" {
		return Process{}, fmt.Errorf("process %d has ended", pid)
	}
	return Process{pid, words[19]}, nil
}

func (p Process) Alive() bool {
	now, err := FindProcess(p.PID)
	return err == nil && now == p
}

// End asks the process to end, and makes it after two seconds.
func (p Process) End() {
	for _, sig := range []syscall.Signal{syscall.SIGTERM, syscall.SIGKILL} {
		if !p.Alive() {
			return
		}
		_ = syscall.Kill(p.PID, sig)
		for end := time.Now().Add(2 * time.Second); p.Alive() && time.Now().Before(end); {
			time.Sleep(5 * time.Millisecond)
		}
	}
}

// Digest is the sha256 of a program, as the agent writes it into its record.
func Digest(path string) (string, error) {
	file, err := os.Open(path)
	if err != nil {
		return "", err
	}
	defer file.Close()
	sum := sha256.New()
	if _, err := io.Copy(sum, file); err != nil {
		return "", err
	}
	return fmt.Sprintf("%x", sum.Sum(nil)), nil
}

// RecordSuccessor names the newcomer in the agent's record of its engine. The newcomer
// has the settings of the old engine, so only the process and the program change.
func RecordSuccessor(path string, old, neu Process, program string) error {
	// The agent writes the record too, and holds the same lock while it does.
	lock, err := os.OpenFile(path+".lock", os.O_CREATE|os.O_RDWR, 0o600)
	if err != nil {
		return err
	}
	defer lock.Close()
	if err := syscall.Flock(int(lock.Fd()), syscall.LOCK_EX); err != nil {
		return err
	}
	raw, err := os.ReadFile(path)
	if err != nil {
		return err
	}
	lines := strings.Split(strings.TrimSpace(string(raw)), "\n")
	if len(lines) != 3 {
		return fmt.Errorf("the record of the engine has %d lines", len(lines))
	}
	words := strings.Fields(lines[0])
	if len(words) != 4 || words[0] != strconv.Itoa(old.PID) || words[1] != old.Born {
		return fmt.Errorf("the record does not name engine %d", old.PID)
	}
	startedAs := map[string]json.RawMessage{}
	if err := json.Unmarshal([]byte(lines[1]), &startedAs); err != nil {
		return err
	}
	if startedAs["program"], err = json.Marshal(program); err != nil {
		return err
	}
	how, err := json.Marshal(startedAs)
	if err != nil {
		return err
	}
	// Whole or not at all, beside the agent's own ".new".
	written := path + ".judge"
	text := fmt.Sprintf("%d %s %s %s\n%s\n%s\n", neu.PID, neu.Born, words[2], words[3], how, lines[2])
	if err := os.WriteFile(written, []byte(text), 0o600); err != nil {
		return err
	}
	return os.Rename(written, path)
}

// StandAlone tells a newcomer that it has passed (Transport.StandAlone).
func StandAlone(socket string) error {
	_, err := ask(socket, judgeRequest{Cmd: "stand_alone"})
	return err
}
