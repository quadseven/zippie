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
	"strings"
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
	join := flag.String("join", "", "colour the newcomer joins as; empty is the one the engine in service has not")
	record := flag.String("record", "", "file the trial record is written to")
	engineRecord := flag.String("engine-record", "",
		"the agent's record of its engine: after a pass the newcomer is written into it and takes the old control socket")
	clock := flag.Float64("clock", 1, "length of the stages, as a part of the real one; for tests")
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

	if *join == "" {
		*join = zippie.NextColour(settings)
	}
	oldEngine, err := zippie.FindProcess(*oldPID)
	if err != nil {
		log.Fatal(err)
	}
	// Read now: a deploy may put another program there before the trial ends.
	program, err := zippie.Digest(*newBin)
	if err != nil {
		log.Fatal(err)
	}

	// Beside the old socket, because only a rename within one file system can give the
	// newcomer its place.
	dir, err := os.MkdirTemp(filepath.Dir(*oldSocket), "judge-")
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
	zippie.OwnSession(cmd)
	if *engineRecord != "" {
		// The file that the agent reads its engine's lines from.
		lines, err := os.OpenFile(strings.TrimSuffix(*engineRecord, ".engine")+".log",
			os.O_CREATE|os.O_APPEND|os.O_WRONLY, 0o600)
		if err != nil {
			log.Fatal(err)
		}
		defer lines.Close()
		cmd.Stderr = lines
	}
	if err := cmd.Start(); err != nil {
		log.Fatal(err)
	}
	defer stdin.Close()

	tr := zippie.NewTrial(time.Now(), shortened(zippie.DefaultTrialLimits(), *clock))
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
		if d.EndOld && *engineRecord != "" {
			// The note says who is in service, so it waits for the hand-over.
			close(passed)
			<-linksKept
			if err := handOver(*oldSocket, newSocket, *engineRecord, oldEngine, cmd.Process.Pid, program); err != nil {
				log.Printf("the newcomer is not handed over, the old engine stays: %v", err)
				_ = cmd.Process.Kill()
				<-exited
				d.Note.Verdict, d.Note.Reason, d.Note.Service = zippie.VerdictFail, "not handed over", "old"
			}
			if err := zippie.WriteNote(*record, d.Note); err != nil {
				log.Fatal(err)
			}
			return
		}
		if err := zippie.WriteNote(*record, d.Note); err != nil {
			log.Fatal(err)
		}
		if d.EndNew || !oldEngine.Alive() {
			// Without the old engine there is nothing to compare with and, while the
			// newcomer holds the port, no way for the agent to start another.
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
			oldEngine.End()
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

// handOver makes the newcomer the agent's engine. Until the record names it, an error
// leaves everything with the old one.
func handOver(oldSocket, newSocket, record string, old zippie.Process, pid int, program string) error {
	neu, err := zippie.FindProcess(pid)
	if err != nil {
		return err
	}
	if err := zippie.StandAlone(newSocket); err != nil {
		return err
	}
	if err := zippie.RecordSuccessor(record, old, neu, program); err != nil {
		return err
	}
	old.End()
	// Only now: the old engine removes its socket when it ends, by its name.
	if err := os.Rename(newSocket, oldSocket); err != nil {
		log.Printf("the newcomer's control socket stays at %s: %v", newSocket, err)
	}
	return nil
}

func shortened(l zippie.TrialLimits, clock float64) zippie.TrialLimits {
	for _, stage := range []*time.Duration{&l.Probe, &l.Tenth, &l.Turn, &l.Carry, &l.NoVerdict} {
		*stage = time.Duration(float64(*stage) * clock)
	}
	return l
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
