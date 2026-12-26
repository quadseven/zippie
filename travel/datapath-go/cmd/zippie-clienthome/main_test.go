package main

import (
	"net/netip"
	"os"
	"path/filepath"
	"strings"
	"testing"
)

// The live client list is an out-of-band Secret, so nothing in CI sees it.
// The manifest header documents its record shape instead. These tests keep
// that documentation honest against the real loader: a loader change that
// alters the required shape fails here, before an image with it is pinned
// over a Secret it cannot read (#592).

const manifestPath = "../../../../deploy/oke/zippie-clienthome/zippie-clienthome.yaml"

// documentedExample returns the JSON between the clients-example markers in
// the manifest header, with the comment prefix removed.
func documentedExample(t *testing.T) string {
	t.Helper()
	raw, err := os.ReadFile(manifestPath)
	if err != nil {
		t.Fatalf("read manifest: %v", err)
	}
	var body []string
	inside, found := false, false
	for _, line := range strings.Split(string(raw), "\n") {
		trimmed := strings.TrimSpace(strings.TrimPrefix(line, "#"))
		switch {
		case trimmed == "clients-example-begin":
			inside, found = true, true
		case trimmed == "clients-example-end":
			inside = false
		case inside:
			body = append(body, trimmed)
		}
	}
	if !found || inside {
		t.Fatalf("manifest header has no complete clients-example block")
	}
	return strings.Join(body, "\n")
}

func writeClients(t *testing.T, content string) string {
	t.Helper()
	path := filepath.Join(t.TempDir(), "clients.json")
	if err := os.WriteFile(path, []byte(content), 0o600); err != nil {
		t.Fatalf("write clients: %v", err)
	}
	return path
}

func TestDocumentedClientRecordLoads(t *testing.T) {
	_, allowed, lists, names, err := loadClients(writeClients(t, documentedExample(t)), testHomeKey(t))
	if err != nil {
		t.Fatalf("the documented client record does not load: %v", err)
	}
	if len(names) != 1 || len(allowed) != 1 {
		t.Fatalf("want 1 client from the example, got names=%v allowed=%v", names, allowed)
	}
	// The example's own `reach`: one page, and not the internet.
	if r := lists[1]; r.internet || len(r.tcp) != 1 || !r.tcp[netip.MustParseAddrPort("192.0.2.1:443")] {
		t.Fatalf("the example's list = %+v, want 192.0.2.1:443 alone", r)
	}
}

func TestRecordWithoutAllowedIPsIsRefused(t *testing.T) {
	// The shape the live Secret had when #573 rolled out: the header's claim
	// that such a record stops the pod rests on this refusal.
	example := documentedExample(t)
	start := strings.Index(example, `"allowed_ips"`)
	if start < 0 {
		t.Fatalf("documented example has no allowed_ips field")
	}
	stripped := strings.TrimRight(example[:start], " \n,") + "}]"
	if _, _, _, _, err := loadClients(writeClients(t, stripped), testHomeKey(t)); err == nil ||
		!strings.Contains(err.Error(), "allowed_ips must not be empty") {
		t.Fatalf("want the empty allowed_ips refusal, got err=%v", err)
	}
}
