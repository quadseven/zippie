//go:build linux

package zippie

import (
	"bufio"
	"os"
	"os/exec"
	"strconv"
	"syscall"
	"testing"
	"time"
)

func TestHelperParentDies(t *testing.T) {
	if os.Getenv("ZIPPIE_JUDGE_PARENT") != "1" {
		return
	}
	child := exec.Command(os.Args[0], "-test.run=^TestHelperChild$")
	child.Env = append(os.Environ(), "ZIPPIE_JUDGE_CHILD=1")
	EndWhenParentDies(child)
	out, err := child.StdoutPipe()
	if err != nil {
		t.Fatal(err)
	}
	if err := child.Start(); err != nil {
		t.Fatal(err)
	}
	line, err := bufio.NewReader(out).ReadString('\n')
	if err != nil {
		t.Fatal(err)
	}
	if _, err := os.Stdout.WriteString(line); err != nil {
		t.Fatal(err)
	}
	select {}
}

func TestHelperChild(t *testing.T) {
	if os.Getenv("ZIPPIE_JUDGE_CHILD") != "1" {
		return
	}
	os.Stdout.WriteString(strconv.Itoa(os.Getpid()) + "\n")
	select {}
}

func TestTheDeathOfTheJudgeEndsTheNewcomer(t *testing.T) {
	parent := exec.Command(os.Args[0], "-test.run=^TestHelperParentDies$")
	parent.Env = append(os.Environ(), "ZIPPIE_JUDGE_PARENT=1")
	out, err := parent.StdoutPipe()
	if err != nil {
		t.Fatal(err)
	}
	if err := parent.Start(); err != nil {
		t.Fatal(err)
	}
	defer syscall.Kill(parent.Process.Pid, syscall.SIGKILL)
	line, err := bufio.NewReader(out).ReadString('\n')
	if err != nil {
		t.Fatal(err)
	}
	childPID, err := strconv.Atoi(line[:len(line)-1])
	if err != nil {
		t.Fatal(err)
	}
	if err := syscall.Kill(parent.Process.Pid, syscall.SIGKILL); err != nil {
		t.Fatal(err)
	}
	deadline := time.Now().Add(2 * time.Second)
	for time.Now().Before(deadline) {
		if !pidLive(childPID) {
			return
		}
		time.Sleep(20 * time.Millisecond)
	}
	t.Fatalf("newcomer %d still running after the judge died", childPID)
}

func pidLive(pid int) bool {
	err := syscall.Kill(pid, 0)
	return err == nil
}
