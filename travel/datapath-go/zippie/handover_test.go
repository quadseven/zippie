//go:build linux

package zippie

import (
	"os"
	"os/exec"
	"path/filepath"
	"testing"
	"time"
)

func TestOnlyTheRecordOfTheOldEngineNamesItsSuccessor(t *testing.T) {
	old, neu := Process{41, "700"}, Process{42, "900"}
	// The agent writes it with json.dumps, blanks behind colon and comma included.
	good := "41 700 7 50\n{\"arguments\": [\"-role=travel\"], \"program\": \"aa\", \"key\": [1, 2, 3]}\n0\n"
	for name, c := range map[string]struct{ before, after string }{
		"its own":                        {good, "42 900 7 50\n{\"arguments\":[\"-role=travel\"],\"key\":[1,2,3],\"program\":\"bb\"}\n0\n"},
		"the number was given out again": {"41 701 7 50\n{}\n0\n", ""},
		"another engine":                 {"43 700 7 50\n{}\n0\n", ""},
		"cut short":                      {"41 700 7 50\n", ""},
		"not JSON":                       {"41 700 7 50\n{\n0\n", ""},
	} {
		t.Run(name, func(t *testing.T) {
			path := filepath.Join(t.TempDir(), "datapath.engine")
			if err := os.WriteFile(path, []byte(c.before), 0o600); err != nil {
				t.Fatal(err)
			}
			err := RecordSuccessor(path, old, neu, "bb")
			want := c.after
			if want == "" {
				want = c.before
			}
			if (err != nil) != (c.after == "") {
				t.Fatalf("error %v", err)
			}
			if got, _ := os.ReadFile(path); string(got) != want {
				t.Fatalf("got  %q\nwant %q", got, want)
			}
		})
	}
}

func TestAProcessThatIgnoresTheRequestIsEnded(t *testing.T) {
	cmd := exec.Command("sh", "-c", "trap '' TERM; echo; while :; do sleep 0.1; done")
	out, err := cmd.StdoutPipe()
	if err != nil {
		t.Fatal(err)
	}
	if err := cmd.Start(); err != nil {
		t.Fatal(err)
	}
	if _, err := out.Read(make([]byte, 1)); err != nil { // the trap is set
		t.Fatal(err)
	}
	p, err := FindProcess(cmd.Process.Pid)
	if err != nil {
		t.Fatal(err)
	}
	if (Process{p.PID, p.Born + "1"}).Alive() {
		t.Fatal("another start time is another process")
	}
	start := time.Now()
	p.End() // not waited for yet, so it is a zombie, which counts as ended
	if p.Alive() || time.Since(start) < 2*time.Second || time.Since(start) > 4*time.Second {
		t.Fatalf("alive %v after %s", p.Alive(), time.Since(start))
	}
	_ = cmd.Wait()
}
