"""The router's pinned Python runtime is installed only from verified inputs (#599).

The vendor firmware ships no Python, so `scripts/install-runtime.sh` builds one
from `travel/gl-mt3000/runtime.lock`. Every input there must carry a sha256 the
script checks, every prune entry must stay inside the install, and the deploy
must not install the feed's interpreter over the pinned one. A lock line that
loses its hash, or a deploy that forgets the skip, would still "work", which is
why these are pinned as text.
"""

from __future__ import annotations

import os
import re
import stat
import subprocess
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[3]
LOCK = REPO_ROOT / "travel" / "gl-mt3000" / "runtime.lock"
INSTALL = REPO_ROOT / "scripts" / "install-runtime.sh"
DEPLOY = REPO_ROOT / "scripts" / "deploy-openwrt.sh"
SHA256 = re.compile(r"^[0-9a-f]{64}$")


def _entries(key: str) -> list[str]:
    return [
        line.split("=", 1)[1]
        for line in LOCK.read_text().splitlines()
        if line.startswith(f"{key}=")
    ]


def test_interpreter_is_pinned_by_version_url_and_hash() -> None:
    (version,) = _entries("PYTHON_VERSION")
    (url,) = _entries("PYTHON_URL")
    (sha,) = _entries("PYTHON_SHA256")
    assert re.fullmatch(r"3\.\d+\.\d+", version)
    assert url.startswith("https://")
    assert "aarch64-unknown-linux-musl" in url
    assert version in url.replace("%2B", "+")
    assert SHA256.match(sha)


def test_every_wheel_has_a_hash_and_an_https_url() -> None:
    wheels = _entries("WHEEL")
    assert wheels, "the agent needs PyNaCl"
    for entry in wheels:
        sha, url = entry.split(" ", 1)
        assert SHA256.match(sha), entry
        assert url.startswith("https://") and url.endswith(".whl"), entry
    assert any("/pynacl-" in w for w in wheels)


def test_prune_entries_stay_inside_the_install() -> None:
    prunes = _entries("PRUNE")
    assert prunes
    for p in prunes:
        assert p and not p.startswith("/") and ".." not in p.split("/"), p
    assert "bin/python3" not in prunes


def test_install_script_verifies_and_stages_before_swapping() -> None:
    text = INSTALL.read_text()
    assert "runtime.lock" in text
    assert "sha256 mismatch" in text
    staged = text.index("/opt/python.new/bin/python3 -")
    swapped = text.index("mv /opt/python.new /opt/python")
    assert staged < swapped, "the staged runtime must pass its check before the swap"
    # Matched as a pattern: a world-writable path anywhere in the script fails this.
    assert not re.search(r"(?<![\w.])/tmp/", text), (
        "nothing is staged or run from a world-writable directory"
    )


def test_the_router_check_imports_every_remaining_compiled_module() -> None:
    # A prune that removes a library a kept module links must fail the install
    # on the router, before the swap, not the first time something imports it.
    text = INSTALL.read_text()
    assert '"lib-dynload"' in text
    assert "importlib.import_module(m)" in text
    assert "assert mods and not bad" in text


def test_terminal_ui_modules_go_with_the_library_they_link() -> None:
    prunes = _entries("PRUNE")
    if "lib/libncursesw.so.6" in prunes:
        assert any("readline" in p for p in prunes)
        assert any("_curses" in p for p in prunes)


def test_deploy_skips_feed_python_under_the_pinned_runtime() -> None:
    text = DEPLOY.read_text()
    assert "PINNED_RUNTIME" in text
    assert '"${pkg}" == python3-*' in text
    skip = text.index('"${pkg}" == python3-*')
    install = text.index("opkg install ${pkg}")
    assert skip < install


def test_install_script_creates_opt_before_staging_dir() -> None:
    text = INSTALL.read_text()
    mk_opt = text.index("mkdir -p /opt")
    mk_stage = text.index("mkdir -m 700 /opt/zippie-runtime.stage")
    assert mk_opt < mk_stage


def test_install_script_prints_ssh_key_hint_when_batchmode_fails(tmp_path: Path) -> None:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    stub_ssh = bin_dir / "ssh"
    stub_ssh.write_text("#!/usr/bin/env bash\nexit 255\n")
    stub_ssh.chmod(stub_ssh.stat().st_mode | stat.S_IXUSR)

    env = dict(os.environ)
    env["PATH"] = f"{bin_dir}:{env.get('PATH', '')}"
    res = subprocess.run(
        ["bash", str(INSTALL), "198.51.100.10"],
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )
    output = res.stdout + res.stderr
    assert res.returncode != 0
    assert "BatchMode=yes" in output
    assert "authorized_keys" in output
    assert "travel/gl-mt3000/README.md" in output
