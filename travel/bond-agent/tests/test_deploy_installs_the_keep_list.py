"""A firmware upgrade must not take the agent with it.

On 2026-12-19 the travel router took a vendor firmware upgrade with its
settings kept, and the whole agent was gone afterwards: package, config, keys,
the pinned runtime, the boot service. An upgrade that keeps settings keeps only
the paths named in /etc/sysupgrade.conf and /lib/upgrade/keep.d/*, and nothing
named the agent. The crontab survived, so cron kept calling scripts that no
longer existed.

These tests check a fixed set of paths against the keep list: the deploy's
REMOTE_ROOT, the config, keys and env, the init script with its rc.d links, the
wrapper, the pinned runtime and its python3 link, and the list itself. They do
not discover install paths, so a path the deploy or the runtime installer starts
to write must be added to the keep list and to these tests by hand.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]
DEPLOY = REPO_ROOT / "scripts" / "deploy-openwrt.sh"
RUNTIME = REPO_ROOT / "scripts" / "install-runtime.sh"
KEEP = REPO_ROOT / "travel" / "gl-mt3000" / "zippie.keep"
INIT = REPO_ROOT / "travel" / "gl-mt3000" / "zippie.init"


@pytest.fixture(scope="module")
def kept() -> list[str]:
    lines = [line.strip() for line in KEEP.read_text().splitlines()]
    return [line for line in lines if line and not line.startswith("#")]


@pytest.fixture(scope="module")
def deploy() -> str:
    return DEPLOY.read_text()


def _is_kept(path: str, kept: list[str]) -> bool:
    return any(path == k or (k.endswith("/") and path.startswith(k)) for k in kept)


def test_every_entry_is_an_absolute_path(kept):
    assert kept, "the keep list is empty"
    for entry in kept:
        assert entry.startswith("/"), entry
        assert " " not in entry, entry


def test_the_deploy_installs_the_keep_list(deploy):
    assert "travel/gl-mt3000/zippie.keep" in deploy
    assert "/lib/upgrade/keep.d/zippie" in deploy


def test_the_keep_list_keeps_itself(kept):
    """Or the upgrade after next has nothing to read."""
    assert _is_kept("/lib/upgrade/keep.d/zippie", kept)


def test_the_agent_package_and_its_config_are_kept(kept, deploy):
    root = re.search(r"^REMOTE_ROOT=(\S+)$", deploy, re.MULTILINE)
    assert root, "the deploy no longer assigns REMOTE_ROOT"
    assert _is_kept(root.group(1).strip('"') + "/zippie/__init__.py", kept)
    for path in ("/etc/zippie/zippie.toml", "/etc/zippie/keys.json", "/etc/zippie/env"):
        assert _is_kept(path, kept), path


def test_the_boot_service_is_kept(kept, deploy):
    for path in ("/etc/init.d/zippie", "/usr/bin/zippie"):
        assert path in deploy, f"the deploy no longer installs {path}"
        assert _is_kept(path, kept), path
    init = INIT.read_text()
    start = re.search(r"^START=(\d+)$", init, re.MULTILINE)
    stop = re.search(r"^STOP=(\d+)$", init, re.MULTILINE)
    assert start and stop, "zippie.init has no START/STOP"
    assert _is_kept(f"/etc/rc.d/S{start.group(1)}zippie", kept)
    assert _is_kept(f"/etc/rc.d/K{stop.group(1)}zippie", kept)


def test_the_pinned_runtime_is_kept(kept):
    runtime = RUNTIME.read_text()
    assert "/opt/python" in runtime
    assert _is_kept("/opt/python/bin/python3", kept)
    assert _is_kept("/usr/bin/python3", kept)
