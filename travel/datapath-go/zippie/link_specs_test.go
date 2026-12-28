package zippie

import (
	"encoding/json"
	"net"
	"path/filepath"
	"testing"
)

// What a successor reads must open the very sockets the running engine holds, and be
// accepted back as a leg set that changes nothing.
func TestTheEngineSaysItsLegsWithTheirPorts(t *testing.T) {
	tr := newTestTransport(t)
	carrying, resting := specFor(t, 3, "hotspot", 40), specFor(t, 5, "phone", 100)
	carrying.MaxKbps, resting.Healthy = 2000, false
	if _, err := tr.SyncLinks([]LinkSpec{carrying, resting}); err != nil {
		t.Fatal(err)
	}
	srv, err := NewControlServer(tr, filepath.Join(t.TempDir(), "c.sock"), "travel")
	if err != nil {
		t.Fatal(err)
	}
	defer srv.Close()

	answer, err := json.Marshal(srv.dispatch([]byte(`{"cmd":"links"}`)))
	if err != nil {
		t.Fatal(err)
	}
	var said struct{ Links []LinkSpec }
	if err := json.Unmarshal(answer, &said); err != nil {
		t.Fatal(err)
	}
	if len(said.Links) != 2 {
		t.Fatalf("%d legs in %s", len(said.Links), answer)
	}
	for i, want := range []LinkSpec{carrying, resting} {
		got := said.Links[i]
		tr.linkMu.RLock()
		port := tr.links[uint8(want.PathID)].conn.LocalAddr().(*net.UDPAddr).Port
		tr.linkMu.RUnlock()
		if got.Port != port || port == 0 {
			t.Errorf("%s: port %d, the socket has %d", want.Name, got.Port, port)
		}
		got.Port = 0
		if got != want {
			t.Errorf("said %+v, was told %+v", got, want)
		}
	}
	if res, err := tr.SyncLinks(said.Links); err != nil || len(res.Rebound)+len(res.Updated)+len(res.Added) != 0 {
		t.Errorf("its own words changed the leg set: %+v, %v", res, err)
	}
}
