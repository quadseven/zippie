"""zippie-clienthome.yaml takes its credentials from Secrets, never from git (#361).

Both the client list and the image pull credential are created out of band.
The target is auto-applied, so a committed client list would overwrite live
pairing state on every push and every scheduled reconcile.
"""

from __future__ import annotations

from pathlib import Path

OKE = Path(__file__).resolve().parents[1]
MANIFEST = OKE / "zippie-clienthome" / "zippie-clienthome.yaml"
TARGETS = OKE / "targets.tsv"


def test_clienthome_is_auto_applied_and_not_marked_parked():
    """The manifest header and deploy target must describe the live state."""
    rows = [
        line.split()
        for line in TARGETS.read_text().splitlines()
        if line.strip() and not line.startswith("#")
    ]
    clienthome = [row for row in rows if row[0] == "zippie-clienthome"]
    assert len(clienthome) == 1
    assert clienthome[0][1] == "auto"

    header = "\n".join(MANIFEST.read_text().splitlines()[:12])
    assert "PARKED" not in header
    assert "must not be applied" not in header


def test_clients_come_from_a_secret_not_a_committed_configmap():
    """The client list is mounted from its out-of-band Secret, never committed."""
    text = MANIFEST.read_text()
    assert "kind: ConfigMap" not in text, "client keys must not be committed"
    # The placeholder this replaced was a `clients.json: []` data key. Any
    # `clients.json:` key in the file is committed client data, whatever kind
    # of object holds it; the `-clients=` flag path has no trailing colon.
    assert "clients.json:" not in text, "client data must not be committed"
    assert "secret: {secretName: zippie-clienthome-clients}" in text


def test_the_private_image_is_pulled_with_the_namespace_pull_secret():
    """The private GHCR image is pulled with the namespace `ghcr` Secret."""
    text = MANIFEST.read_text()
    assert "imagePullSecrets:\n        - name: ghcr\n" in text


def test_the_pod_sees_the_hosts_own_addresses():
    """The program refuses packets to the host it runs on, and reads the host's
    addresses from its own network namespace (egress.go, #765)."""
    assert MANIFEST.read_text().count("\n      hostNetwork: true\n") == 1
