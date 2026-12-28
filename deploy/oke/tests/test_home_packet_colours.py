"""The home packet process is two colours beside the tunnel pod (#805).

A change of the packet code rewrites only the resting colour. The serving
colour, the tunnel, its key and its address rules stay as they were.
"""

from __future__ import annotations

import importlib.util
import re
import shutil
import socket
import subprocess
from pathlib import Path

OKE = Path(__file__).resolve().parents[1]
PACKET = OKE / "zippie-home-packet"
TUNNEL = OKE / "zippie-home" / "zippie-home.yaml"

HA_EXEMPT = (
    "# ha-exempt: node pin, both colours share the node that holds the tunnel "
    "and its public address (#805)"
)


def _load(path: Path, name: str):
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        raise AssertionError(f"cannot load {path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _render(root: Path) -> str:
    done = subprocess.run(
        ["kubectl", "kustomize", str(root)],
        check=False,
        capture_output=True,
        text=True,
    )
    assert done.returncode == 0, done.stderr
    return done.stdout


def _colours(rendered: str) -> dict[str, str]:
    found: dict[str, list[str]] = {"serving": [], "resting": []}
    for doc in rendered.split("\n---\n"):
        match = re.search(r"zippie\.dev/colour: (serving|resting)\s*$", doc, re.M)
        if match is None:
            continue
        found[match.group(1)].append(doc.strip())
    return {name: "\n---\n".join(sorted(docs)) for name, docs in found.items()}


def _assert_only_resting_changed(before: dict[str, str], after: dict[str, str]) -> None:
    assert before["serving"] == after["serving"]
    assert before["serving"]
    assert before["resting"] != after["resting"]
    assert "packet code change" not in after["serving"]
    assert "packet code change" in after["resting"]


def _wired(root: Path) -> dict[str, str]:
    """What each colour ships: its Deployment plus the file that feeds it."""
    kustom = (root / "kustomization.yaml").read_text(encoding="utf-8")
    manifest = (root / "packet.yaml").read_text(encoding="utf-8")
    assert "name: zippie-home-packet-resting\n    files:\n      - packet.py\n" in kustom
    assert (
        "name: zippie-home-packet-serving\n    files:\n      - serving/packet.py\n"
        in kustom
    )
    docs = manifest.split("\n---\n")
    bodies = {}
    for colour, filename in (
        ("serving", "serving/packet.py"),
        ("resting", "packet.py"),
    ):
        doc = next(
            item
            for item in docs
            if "kind: Deployment" in item
            and f"name: zippie-home-packet-{colour}\n" in item
        )
        code = (root / filename).read_text(encoding="utf-8")
        bodies[colour] = doc + "\n" + code
    return bodies


def test_a_change_of_the_packet_code_changes_only_the_resting_colour(tmp_path):
    """Rendered manifests: the serving colour is byte for byte the same."""
    changed = tmp_path / "packet"
    shutil.copytree(PACKET, changed)
    source = changed / "packet.py"
    source.write_text(source.read_text(encoding="utf-8") + "\n# packet code change\n")
    _assert_only_resting_changed(_wired(PACKET), _wired(changed))
    if shutil.which("kubectl") is None:
        return
    _assert_only_resting_changed(_colours(_render(PACKET)), _colours(_render(changed)))


def test_both_colours_run_on_the_tunnel_node_and_share_its_port():
    """The manifests pin both colours, and the two processes bind one UDP port."""
    rendered = (PACKET / "packet.yaml").read_text(encoding="utf-8")
    assert rendered.count("\n      hostNetwork: true\n") == 2
    assert rendered.count('\n        zippie.dev/home-exit: "true"\n') == 2
    # Once on the selector and once on the pod. The selector has to carry it.
    assert rendered.count("zippie.dev/colour: serving") == 2
    assert rendered.count("zippie.dev/colour: resting") == 2
    resting = _load(PACKET / "packet.py", "packet_resting")
    serving = _load(PACKET / "serving" / "packet.py", "packet_serving")
    first = resting.listen(0)
    port = first.getsockname()[1]
    second = serving.listen(port)
    try:
        second.sendto(b"across", ("127.0.0.1", port))
        got = b""
        for sock in (first, second):
            sock.settimeout(1)
            try:
                data, _addr = sock.recvfrom(64)
            except (TimeoutError, socket.timeout):
                continue
            got += data
        assert got == b"across"
    finally:
        first.close()
        second.close()


def test_the_packet_workload_has_no_tunnel_key_or_address_rules():
    """Those stay on the pod that already holds them."""
    text = (PACKET / "packet.yaml").read_text(encoding="utf-8")
    text += (PACKET / "kustomization.yaml").read_text(encoding="utf-8")
    for forbidden in (
        "persistentVolumeClaim",
        "zippie-home-state",
        "NET_ADMIN",
        "iptables",
        "wireguard",
        "pb-home0",
        "MASQUERADE",
        "secretName",
        "server.json",
    ):
        assert forbidden not in text
    tunnel = TUNNEL.read_text(encoding="utf-8")
    assert "zippie-home-state" in tunnel
    assert "NET_ADMIN" in tunnel
    assert "zippie-home-packet" not in tunnel


def test_the_packet_target_is_not_a_start():
    """Mode none keeps the directory registered and leaves nothing to start."""
    rows = [
        line.split()
        for line in (OKE / "targets.tsv").read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.startswith("#")
    ]
    packet = [row for row in rows if row[0] == "zippie-home-packet"]
    assert packet == [["zippie-home-packet", "none", "-", "-"]]


def test_the_node_pin_carries_a_ticketed_ha_exempt_comment():
    """The comment sits on the workload name and names the ticket."""
    text = (PACKET / "packet.yaml").read_text(encoding="utf-8")
    for name in ("zippie-home-packet-serving", "zippie-home-packet-resting"):
        assert f"{HA_EXEMPT}\n  name: {name}\n" in text
    assert text.count('zippie.dev/home-exit: "true"') == 2
