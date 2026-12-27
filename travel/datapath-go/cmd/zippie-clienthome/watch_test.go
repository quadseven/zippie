package main

import (
	"os"
	"path/filepath"
	"testing"
	"time"
)

func TestAChangedFileIsReportedOnceAndAnUnchangedOneIsNot(t *testing.T) {
	const every = 5 * time.Millisecond
	for _, c := range []struct {
		name   string
		change func(t *testing.T, path string)
		want   bool
	}{
		{"nothing", func(*testing.T, string) {}, false},
		{"written again with the same content", func(t *testing.T, path string) {
			replaceFile(t, path, "one phone")
		}, false},
		{"a phone taken off", func(t *testing.T, path string) { replaceFile(t, path, "no phone") }, true},
		{"the file gone", func(t *testing.T, path string) {
			if err := os.Remove(path); err != nil {
				t.Fatal(err)
			}
		}, true},
	} {
		t.Run(c.name, func(t *testing.T) {
			dir := t.TempDir()
			key, list := filepath.Join(dir, "key"), filepath.Join(dir, "list")
			replaceFile(t, key, "a key")
			replaceFile(t, list, "one phone")
			w, err := newFileWatch(key, list)
			if err != nil {
				t.Fatal(err)
			}
			changed := make(chan string, 1)
			go func() { changed <- w.wait(every) }()
			time.Sleep(4 * every)
			c.change(t, list)
			select {
			case path := <-changed:
				if !c.want || path != list {
					t.Fatalf("reported %q, want a report of the list: %v", path, c.want)
				}
			case <-time.After(60 * every):
				if c.want {
					t.Fatal("the change was not noticed")
				}
			}
		})
	}
}

// replaceFile swaps the content in one step, as the kubelet does for a mount.
func replaceFile(t *testing.T, path, content string) {
	t.Helper()
	next := path + ".next"
	if err := os.WriteFile(next, []byte(content), 0o600); err != nil {
		t.Fatal(err)
	}
	if err := os.Rename(next, path); err != nil {
		t.Fatal(err)
	}
}

func TestAChangeBetweenReadingAndLoadingIsNotMissed(t *testing.T) {
	path := filepath.Join(t.TempDir(), "list")
	replaceFile(t, path, "one phone")
	w, err := newFileWatch(path)
	if err != nil {
		t.Fatal(err)
	}
	replaceFile(t, path, "no phone") // Before anybody waits.
	changed := make(chan string, 1)
	go func() { changed <- w.wait(time.Millisecond) }()
	select {
	case <-changed:
	case <-time.After(5 * time.Second):
		t.Fatal("a change made before the watch began was missed")
	}
}

func TestAMissingFileIsAnErrorAtTheStart(t *testing.T) {
	if _, err := newFileWatch(filepath.Join(t.TempDir(), "absent")); err == nil {
		t.Fatal("a missing file was taken")
	}
}
