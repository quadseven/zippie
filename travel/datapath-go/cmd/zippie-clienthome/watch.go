package main

import (
	"crypto/sha256"
	"fmt"
	"os"
	"time"
)

// listCheck is how often the client list and home's key are read again.
const listCheck = 5 * time.Second

// fileWatch notices that a file no longer holds what it held at the start.
//
// The list is read once. A phone taken off it, or a place taken from a phone,
// would otherwise stay allowed until somebody restarts the program. So a change
// ends the program, and the pod starts again with the new list. That also ends
// every connection that is open through the tunnel, which a reload of the list
// alone would not.
type fileWatch struct {
	paths []string
	held  [][sha256.Size]byte
}

// newFileWatch reads the files. Call it before they are loaded, so that a change
// in between is noticed too.
func newFileWatch(paths ...string) (*fileWatch, error) {
	w := &fileWatch{paths: paths}
	for _, p := range paths {
		raw, err := os.ReadFile(p)
		if err != nil {
			return nil, fmt.Errorf("read %s: %w", p, err)
		}
		w.held = append(w.held, sha256.Sum256(raw))
	}
	return w, nil
}

// wait returns the first path whose content has changed. A file that cannot be
// read counts: a list nobody can read allows nobody.
func (w *fileWatch) wait(every time.Duration) string {
	for {
		for i, p := range w.paths {
			if raw, err := os.ReadFile(p); err != nil || sha256.Sum256(raw) != w.held[i] {
				return p
			}
		}
		time.Sleep(every)
	}
}
