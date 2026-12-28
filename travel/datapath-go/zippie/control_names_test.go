package zippie

import (
	"testing"
	"time"
)

// A lookup takes as long as the resolver likes, and the whole list waits behind it (#844).
func TestANameIsRefusedAtOnceAndTheNextListIsApplied(t *testing.T) {
	t.Parallel()
	tr := newTestTransport(t)
	named := specFor(t, 0, "home", 100)
	good := named

	for _, remote := range []string{"home.invalid:51820", "localhost:51820", ":51820", "[::1]:51820", "192.0.2.1"} {
		named.Remote = remote
		start := time.Now()
		if _, err := tr.SyncLinks([]LinkSpec{named}); err == nil {
			t.Errorf("%q was accepted, want an address alone", remote)
		}
		if took := time.Since(start); took > 100*time.Millisecond {
			t.Errorf("refusing %q took %v, so it was looked up", remote, took)
		}
	}

	start := time.Now()
	res, err := tr.SyncLinks([]LinkSpec{good})
	if err != nil || len(res.Added) != 1 {
		t.Fatalf("the next list was not applied: %+v, %v", res, err)
	}
	if took := time.Since(start); took > 100*time.Millisecond {
		t.Errorf("the next list took %v", took)
	}
}
