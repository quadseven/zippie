// Command zippie-judge runs a newcomer beside the engine in service and
// ends it when the packets say it is worse. It does not replace the agent.
package main

import (
	"flag"
	"fmt"
	"log"
	"os"
	"os/exec"
	"path/filepath"
	"syscall"
	"time"

	"github.com/quadseven/zippie-datapath/zippie"
)

// mirrorEvery is how often the newcomer gets the links of the engine in service and
// probes them, which is how often the agent does it for that engine.
const mirrorEvery = time.Second

const mirrorRetry = 100 * time.Millisecond

func main() {
	oldSocket := flag.String("old-socket", "", "control socket of the engine in service")
	oldPID := flag.Int("old-pid", 0, "process of that engine: its settings are the newcomer's, and it is ended only after a pass")
	newBin := flag.String("new-bin", "", "newcomer program")
	join := flag.String("join", "odd", "colour the newcomer joins as")
	record := flag.String("record", "", "file the trial record is written to")
	poll := flag.Duration("poll", 100*time.Millisecond, "how often both engines are read")
	flag.Parse()
	if *record == "" {
		log.Fatal("need -record")
	}
	if resumed(*record) {
		return
	}
	if *oldSocket == "" || *newBin == "" || *oldPID <= 0 {
		log.Fatal("need -old-socket, -old-pid and -new-bin")
	}
	settings, err := zippie.EngineArgs(*oldPID)
	if err != nil {
		log.Fatalf("the settings of the engine in service: %v", err)
	}

	dir, err := os.MkdirTemp("", "zippie-judge-")
	if err != nil {
		log.Fatal(err)
	}
	defer os.RemoveAll(dir)
	newSocket := filepath.Join(dir, "new.sock")
	cmd := exec.Command(*newBin, zippie.NewcomerArgs(settings, newSocket, *join)...)
	stdin, err := cmd.StdinPipe()
	if err != nil {
		log.Fatal(err)
	}
	zippie.EndWhenParentDies(cmd)
	if err := cmd.Start(); err != nil {
		log.Fatal(err)
	}
	defer stdin.Close()

	tr := zippie.NewTrial(time.Now(), zippie.DefaultTrialLimits())
	if err := zippie.WriteNote(*record, tr.Note()); err != nil {
		log.Fatal(err)
	}
	exited := make(chan struct{})
	go func() {
		_ = cmd.Wait()
		close(exited)
	}()
	tick := time.NewTicker(*poll)
	defer tick.Stop()
	passed, linksKept := make(chan struct{}), make(chan struct{})
	go func() {
		defer close(linksKept)
		keepLinks(*oldSocket, newSocket, passed, exited)
	}()
	for range tick.C {
		now := time.Now()
		old := readEngine(*oldSocket, now, true)
		neu := readEngine(newSocket, now, stillRunning(exited))
		d := tr.Step(now, old, neu)
		if stillRunning(exited) {
			_ = zippie.SetShare(newSocket, d.Share)
		}
		if err := zippie.WriteNote(*record, d.Note); err != nil {
			log.Fatal(err)
		}
		if d.EndNew {
			_ = stdin.Close()
			if cmd.Process != nil {
				_ = cmd.Process.Kill()
			}
			<-exited
			return
		}
		if d.EndOld {
			// An engine that ends, or another one on its socket, has no links to give.
			close(passed)
			<-linksKept
			if *oldPID > 0 {
				_ = syscall.Kill(*oldPID, syscall.SIGTERM)
			}
			<-exited
			return
		}
	}
}

// keepLinks runs beside the judging loop: a frozen newcomer leaves each question waiting
// for a second, and the loop has to end that newcomer, not wait with it.
func keepLinks(oldSocket, newSocket string, passed, exited <-chan struct{}) {
	trouble := ""
	for wait := time.Duration(0); ; {
		select {
		case <-passed:
			return
		case <-exited:
			return
		case <-time.After(wait):
		}
		missing, err := zippie.MirrorLinks(oldSocket, newSocket)
		wait = mirrorEvery
		if err != nil {
			wait = mirrorRetry // a newcomer that starts has no socket yet
		}
		said := ""
		if err != nil || len(missing) > 0 {
			said = fmt.Sprintf("links of the newcomer: not opened %v, error %v", missing, err)
		}
		if said != "" && said != trouble {
			log.Print(said)
		}
		trouble = said
	}
}

func resumed(path string) bool {
	note, err := zippie.ReadNote(path)
	if err != nil {
		return false
	}
	if note.Verdict != zippie.VerdictInProgress {
		return false
	}
	log.Printf("a restart in the middle leaves the version in service")
	return true
}

func readEngine(socket string, now time.Time, alive bool) zippie.EngineSample {
	sample, err := zippie.SampleFromControl(socket, now, alive)
	if err != nil {
		return zippie.EngineSample{At: now, Alive: alive}
	}
	sample.Alive = alive
	return sample
}

func stillRunning(exited <-chan struct{}) bool {
	select {
	case <-exited:
		return false
	default:
		return true
	}
}
