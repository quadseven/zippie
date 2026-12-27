"""The guest deny hook applies the radio access list for listed MACs only."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
SCRIPT = ROOT / "travel" / "gl-mt3000" / "guest-deny.sh"
HOOK = ROOT / "travel" / "gl-mt3000" / "guest-deny.hotplug"
KEEP = ROOT / "travel" / "gl-mt3000" / "zippie.keep"


def mac(n: int) -> str:
    """A MAC from the block reserved for documentation (RFC 7042)."""
    return ":".join(["00", "00", "5e", "00", "53", f"{n:02x}"])


def _run(
    tmp_path: Path,
    listing: str | None,
    ifaces: str = "g1 g2",
    present: tuple[str, ...] = ("g1", "g2"),
):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    calls = tmp_path / "calls"
    (bin_dir / "iwpriv").write_text(f'#!/bin/sh\necho "$*" >> {calls}\n')
    (bin_dir / "logger").write_text("#!/bin/sh\nexit 0\n")
    for f in bin_dir.iterdir():
        f.chmod(0o755)
    sysnet = tmp_path / "sysnet"
    for name in present:
        (sysnet / name).mkdir(parents=True)
    lst = tmp_path / "deny.list"
    if listing is not None:
        lst.write_text(listing)
    script = SCRIPT.read_text().replace("/sys/class/net/", f"{sysnet}/")
    runner = tmp_path / "guest-deny.sh"
    runner.write_text(script)
    env = {
        "PATH": f"{bin_dir}:/usr/bin:/bin",
        "ZIPPIE_GUEST_DENY_LIST": str(lst),
        "ZIPPIE_GUEST_IFACES": ifaces,
    }
    out = subprocess.run(["sh", str(runner)], capture_output=True, text=True, env=env, check=False)
    lines = calls.read_text().splitlines() if calls.exists() else []
    return out, lines


def test_a_listed_mac_is_denied_and_disconnected_on_every_guest_radio(tmp_path: Path) -> None:
    out, calls = _run(tmp_path, f"# phone\n{mac(204)}\n")
    assert out.returncode == 0
    for iface in ("g1", "g2"):
        assert f"{iface} set AccessPolicy=2" in calls
        assert f"{iface} set ACLAddEntry={mac(204).upper()}" in calls
        assert f"{iface} set DisConnectSta={mac(204).upper()}" in calls


def test_no_list_touches_nothing(tmp_path: Path) -> None:
    out, calls = _run(tmp_path, None)
    assert out.returncode == 0
    assert calls == []


@pytest.mark.parametrize("listing", ["", "# none\n\nnot-a-mac\n"], ids=["empty", "no valid mac"])
def test_a_list_without_a_valid_mac_touches_nothing(tmp_path: Path, listing: str) -> None:
    out, calls = _run(tmp_path, listing)
    assert out.returncode == 0
    assert calls == []


def test_a_missing_radio_is_skipped(tmp_path: Path) -> None:
    out, calls = _run(tmp_path, f"{mac(204)}\n", present=("g2",))
    assert out.returncode == 0
    assert not any(c.startswith("g1 ") for c in calls)
    assert f"g2 set ACLAddEntry={mac(204).upper()}" in calls


def test_the_hook_reapplies_only_for_guest_radios_and_both_are_kept() -> None:
    hook = HOOK.read_text()
    assert "add:rax1|add:ra1)" in hook and "/usr/bin/zippie-guest-deny" in hook
    keep = KEEP.read_text().splitlines()
    assert "/usr/bin/zippie-guest-deny" in keep
    assert "/etc/hotplug.d/net/90-zippie-guest-deny" in keep
    assert "/etc/zippie/" in keep
