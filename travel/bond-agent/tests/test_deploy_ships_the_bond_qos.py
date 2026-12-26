"""The deploy installs the bond's shaper script and respects the operator (#763).

The functions of scripts/lib/ship-bond-qos.sh run here for real: `ssh_run` is a
local shell, and `uci`, `tc` and the sqm service are stand-ins that keep their
state in files.
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[3]
DEPLOY = REPO / "scripts" / "deploy-openwrt.sh"
LIB = REPO / "scripts" / "lib" / "ship-bond-qos.sh"
QOS = REPO / "travel" / "gl-mt3000" / "zippie_bond.qos"

UCI = """#!/bin/sh
echo "$*" >> "$ROUTER/uci.calls"
case "$*" in
"-q get sqm.pbz0") [ -d "$ROUTER/uci" ] && echo queue ;;
"-q get "*) cat "$ROUTER/uci/${3##*.}" 2>/dev/null ;;
"set "*) kv=${2#sqm.pbz0.}; echo "${kv#*=}" > "$ROUTER/uci/${kv%%=*}" ;;
esac
"""
TC = """#!/bin/sh
if [ -f "$ROUTER/cake" ]; then echo "qdisc cake 800b: root refcnt 2"
else echo "qdisc noqueue 0: root refcnt 2"; fi
"""


@pytest.fixture()
def router(tmp_path):
    for name in ("bin", "sqm", "uci"):
        (tmp_path / name).mkdir()
    for name, body in (("uci", UCI), ("tc", TC)):
        (tmp_path / "bin" / name).write_text(body)
        (tmp_path / "bin" / name).chmod(0o755)
    return tmp_path


def configure(router, **values):
    for key, value in values.items():
        (router / "uci" / key).write_text(f"{value}\n")


def sh(router, body):
    prelude = f"""
set -euo pipefail
die() {{ echo "FAILED: $*" >&2; exit 1; }}
md5_of() {{ md5sum "$1" | cut -d' ' -f1; }}
ssh_run() {{ sh -c "${{*//\\/etc\\/init.d\\/sqm/touch $ROUTER/restarted; true}}"; }}
. {LIB}
"""
    return subprocess.run(
        ["bash", "-c", prelude + body],
        env={**os.environ, "ROUTER": str(router), "PATH": f"{router}/bin:{os.environ['PATH']}"},
        capture_output=True,
        text=True,
        timeout=60,
    )


def ship(router):
    proc = sh(router, f"ship_bond_qos {QOS} {router}/sqm")
    assert proc.returncode == 0, proc.stderr
    return proc.stdout


def written(router):
    calls = router / "uci.calls"
    lines = calls.read_text().splitlines() if calls.exists() else []
    return [line for line in lines if line.startswith("set ")]


def test_the_script_arrives_whole(router):
    ship(router)
    assert (router / "sqm" / "zippie_bond.qos").read_bytes() == QOS.read_bytes()
    assert [p.name for p in (router / "sqm").iterdir()] == ["zippie_bond.qos"]


def test_a_router_without_the_package_stops_the_deploy(router):
    (router / "sqm").rmdir()
    proc = sh(router, f"ship_bond_qos {QOS} {router}/sqm")
    assert proc.returncode != 0
    assert "sqm-scripts is not installed" in proc.stderr


@pytest.mark.parametrize("enabled", ["0", "1"])
def test_the_first_move_to_our_script_switches_the_shaper_off(router, enabled):
    """Nobody chose the 1 that an earlier deploy wrote, and the shaper costs speed."""
    configure(router, script="piece_of_cake.qos", enabled=enabled, download="7000")
    ship(router)
    first = ["set sqm.pbz0.script=zippie_bond.qos", "set sqm.pbz0.enabled=0"]
    assert written(router) == first
    # The operator switches it on, and the next deploy leaves that alone.
    configure(router, enabled="1")
    ship(router)
    assert written(router) == first
    assert (router / "uci" / "download").read_text().strip() == "7000"


@pytest.mark.parametrize("script", ["simple.qos", "zippie_bond.qos"])
def test_a_section_with_another_script_is_not_touched(router, script):
    configure(router, script=script, enabled="1")
    ship(router)
    assert written(router) == []


def test_a_switched_off_section_is_left_off_and_says_how_to_switch_it_on(router):
    configure(router, enabled="0")
    proc = sh(router, "start_and_check_bond_shaper")
    assert proc.returncode == 0, proc.stderr
    assert "uci set sqm.pbz0.enabled=1; uci commit sqm" in proc.stdout
    assert not (router / "restarted").exists()


def test_a_shaper_that_runs_while_switched_off_is_taken_away(router):
    configure(router, enabled="0")
    (router / "cake").touch()
    proc = sh(router, "start_and_check_bond_shaper")
    assert proc.returncode == 0, proc.stderr
    assert (router / "restarted").exists()


def test_a_new_section_starts_switched_off():
    body = DEPLOY.read_text()
    created = body[body.index("uci set sqm.pbz0=queue") :]
    assert "uci set sqm.pbz0.enabled=0" in created
    assert "uci set sqm.pbz0.enabled=1" not in body


def test_a_missing_shaper_is_started_and_its_absence_does_not_stop_the_deploy(router):
    configure(router, enabled="1")
    proc = sh(router, "start_and_check_bond_shaper")
    assert proc.returncode == 0, proc.stderr
    assert (router / "restarted").exists()
    assert "WARNING: pbz0 has no cake qdisc" in proc.stdout


def test_a_running_shaper_is_not_restarted(router):
    configure(router, enabled="1")
    (router / "cake").touch()
    proc = sh(router, "start_and_check_bond_shaper")
    assert "pbz0 qdisc: cake" in proc.stdout
    assert not (router / "restarted").exists()


def test_the_deploy_ships_the_script_before_it_creates_the_section():
    body = DEPLOY.read_text()
    shipped = body.index('ship_bond_qos "${REPO_ROOT}/travel/gl-mt3000/zippie_bond.qos"')
    created = body.index("uci set sqm.pbz0.script=${BOND_QOS}")
    checked = body.index("\nstart_and_check_bond_shaper\n")
    assert shipped < created < checked
