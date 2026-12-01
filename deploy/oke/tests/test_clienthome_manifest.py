"""zippie-clienthome.yaml takes its credentials from Secrets, never from git (#361).

Both the client list and the image pull credential are created out of band.
The target is auto-applied, so a committed client list would overwrite live
pairing state on every push and every scheduled reconcile.
"""

from __future__ import annotations

from pathlib import Path

OKE = Path(__file__).resolve().parents[1]
MANIFEST = OKE / "zippie-clienthome" / "zippie-clienthome.yaml"


def test_clients_come_from_a_secret_not_a_committed_configmap():
    """The client list is mounted from its out-of-band Secret, never committed."""
    text = MANIFEST.read_text()
    assert "kind: ConfigMap" not in text, "client keys must not be committed"
    assert "kind: Secret" not in text, "the client Secret is created out of band"
    assert "secret: {secretName: zippie-clienthome-clients}" in text


def test_the_private_image_is_pulled_with_the_namespace_pull_secret():
    """The private GHCR image is pulled with the namespace `ghcr` Secret."""
    text = MANIFEST.read_text()
    assert "imagePullSecrets:\n        - name: ghcr\n" in text
