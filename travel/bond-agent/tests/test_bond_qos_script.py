"""The bond's own shaper script starts where the package's refuses pbz0 (#763).

`travel/gl-mt3000/zippie_bond.qos` runs here in a real shell, between stand-ins
for sqm-scripts (`functions.sh`, `piece_of_cake.qos`, cut down to what the
published start-sqm and stop-sqm use) and for `tc` and `ip`. The firmware's
check is the one read on a router on 2026-12-26: it asks netifd for a network
whose device is the interface, and netifd does not know pbz0.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

QOS = Path(__file__).resolve().parents[2] / "gl-mt3000" / "zippie_bond.qos"

FUNCTIONS = """
TC_BINARY=tc
IP_BINARY=ip
sqm_error() { echo "SQM: $*" >&2; }
sqm_start_default() {
    DEV=ifb4$IFACE
    ip link add "$DEV" type ifb || return 1
    if [ "$UPLINK" -ne 0 ]; then egress || return 1; fi
    if [ "$DOWNLINK" -ne 0 ]; then ingress || return 1; fi
    return 0
}
"""
PIECE_OF_CAKE = """
egress() { tc qdisc add dev "$IFACE" root cake bandwidth "${UPLINK}kbit"; }
ingress() {
    tc qdisc add dev "$IFACE" handle ffff: ingress
    tc qdisc add dev "$DEV" root cake bandwidth "${DOWNLINK}kbit"
    tc filter add dev "$IFACE" parent ffff: action mirred egress redirect dev "$DEV"
}
"""
FIRMWARE_CHECK = """
sqm_iface_is_up() { return 1; }
sqm_start() {
    if ! sqm_iface_is_up "$IFACE"; then
        echo "Interface $IFACE is not up, skipping SQM start."
        return 1
    fi
    sqm_start_default
}
"""
# Files under $STATE are the kernel: qdisc.<dev>.root, qdisc.<dev>.ingress, dev.<dev>.
TC = """#!/bin/sh
case "$1 $2" in
"qdisc show") [ -f "$STATE/qdisc.$4.root" ] && echo "qdisc cake 800b: root refcnt 2"; exit 0 ;;
"qdisc add")
    case "$*" in
    *"$BROKEN"*) echo "Error: Specified qdisc kind is unknown." >&2; exit 2 ;;
    *" root cake "*) touch "$STATE/qdisc.$4.root" ;;
    *" ingress") touch "$STATE/qdisc.$4.ingress" ;;
    esac ;;
"filter add") [ -f "$STATE/qdisc.$4.ingress" ] || exit 2 ;;
"qdisc del")
    for last; do :; done
    rm "$STATE/qdisc.$4.$last" 2>/dev/null || exit 2 ;;
esac
"""
IP = """#!/bin/sh
case "$1 $2" in
"link add") touch "$STATE/dev.$3" ;;
"link del") rm -f "$STATE/dev.$3" "$STATE/qdisc.$3.root" ;;
esac
"""


def start(tmp_path, *, script=QOS, check=True, up=1200, down=5000, broken="nothing"):
    """What start-sqm does: read the functions, read the script, start it."""
    lib, state, bin_ = tmp_path / "lib", tmp_path / "state", tmp_path / "bin"
    for d in (lib, state, bin_):
        d.mkdir()
    (lib / "functions.sh").write_text(FUNCTIONS)
    (lib / "piece_of_cake.qos").write_text(PIECE_OF_CAKE + (FIRMWARE_CHECK if check else ""))
    for name, body in (("tc", TC), ("ip", IP)):
        (bin_ / name).write_text(body)
        (bin_ / name).chmod(0o755)
    body = f"""
. "$SQM_LIB_DIR/functions.sh"
. "{script or lib / "piece_of_cake.qos"}"
if type sqm_start >/dev/null 2>&1; then sqm_start; else sqm_start_default; fi
"""
    proc = subprocess.run(
        ["sh", "-c", body],
        env={
            "PATH": f"{bin_}:/usr/bin:/bin",
            "SQM_LIB_DIR": str(lib),
            "STATE": str(state),
            "BROKEN": broken,
            "IFACE": "pbz0",
            "UPLINK": str(up),
            "DOWNLINK": str(down),
        },
        capture_output=True,
        text=True,
        timeout=30,
    )
    return proc, sorted(p.name for p in state.iterdir())


WHOLE = ["dev.ifb4pbz0", "qdisc.ifb4pbz0.root", "qdisc.pbz0.ingress", "qdisc.pbz0.root"]


def test_the_packages_own_script_refuses_the_bond(tmp_path):
    """The defect, so that the stand-ins are known to have it."""
    proc, state = start(tmp_path, script=None)
    assert proc.returncode != 0
    assert "is not up, skipping" in proc.stdout
    assert state == []


@pytest.mark.parametrize("check", [True, False], ids=["firmware-check", "no-check"])
def test_the_bond_is_shaped_both_ways(tmp_path, check):
    proc, state = start(tmp_path, check=check)
    assert (proc.returncode, proc.stderr) == (0, "")
    assert state == WHOLE


@pytest.mark.parametrize("check", [True, False], ids=["firmware-check", "no-check"])
@pytest.mark.parametrize("broken", ["dev pbz0 root", "handle ffff: ingress", "dev ifb4pbz0 root"])
def test_a_start_that_breaks_off_leaves_nothing_behind(tmp_path, broken, check):
    proc, state = start(tmp_path, broken=broken, check=check)
    assert proc.returncode != 0
    assert "no whole shaper on pbz0" in proc.stderr
    assert state == []


def test_one_direction_at_zero_is_not_a_broken_start(tmp_path):
    proc, state = start(tmp_path, down=0)
    assert proc.returncode == 0
    assert "qdisc.pbz0.root" in state
