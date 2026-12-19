"""lan-health.sh must find the resolver dnsmasq advertises by default (#602).

With no explicit `dhcp-option=lan,6,...` line, dnsmasq hands DHCP clients its
own address as the resolver. The check used to read only the explicit line, so
a stock router whose clients resolved perfectly was reported as
`dhcp-advertises-no-dns`, and lan-guard.sh reverted its config twice to "fix"
a LAN that was never broken.

The router's tools are stubbed on PATH (uci, nslookup, curl) and the script's
fixed dnsmasq config path is rewritten into tmp_path, the same way
test_lan_guard_bounded_revert.py rewrites lan-guard.sh, so the shipped script
carries no test-only knobs.
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "gl-mt3000" / "lan-health.sh"
LAN = "192.0.2.1"
EXPLICIT = "192.0.2.53"


@pytest.fixture
def router(tmp_path):
    """Return a runner: (dnsmasq config text, resolvers that answer) -> result."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    etc = tmp_path / "etc"
    etc.mkdir()
    alive = tmp_path / "alive"

    (bin_dir / "uci").write_text(f'#!/bin/sh\necho "{LAN}/24"\n')
    # busybox-shaped nslookup: the server first, then the answer section. It
    # answers only when asked through a resolver listed in `alive`.
    (bin_dir / "nslookup").write_text(
        "#!/bin/sh\n"
        f'grep -qx "$2" "{alive}" 2>/dev/null || exit 1\n'
        'printf "Server: %s\\nAddress 1: %s\\n\\nName: %s\\nAddress 1: 198.51.100.7\\n" '
        '"$2" "$2" "$1"\n'
    )
    (bin_dir / "curl").write_text("#!/bin/sh\necho '<HTML><BODY>Success</BODY></HTML>'\n")
    for f in bin_dir.iterdir():
        f.chmod(0o755)

    script = tmp_path / "lan-health.sh"
    text = SCRIPT.read_text()
    assert "/var/etc/dnsmasq.conf.cfg*" in text, "config path moved; update the rewrite"
    script.write_text(text.replace("/var/etc/dnsmasq.conf.cfg*", f"{etc}/dnsmasq.conf.cfg*"))
    script.chmod(0o755)

    def run(conf: str, answering: list[str]) -> subprocess.CompletedProcess:
        (etc / "dnsmasq.conf.cfg01411c").write_text(conf)
        alive.write_text("".join(f"{a}\n" for a in answering))
        env = {**os.environ, "PATH": f"{bin_dir}:{os.environ['PATH']}"}
        return subprocess.run(
            ["sh", str(script)], capture_output=True, text=True, env=env, check=False
        )

    return run


STOCK = "domain-needed\nlocal-service\ndhcp-range=lan,192.0.2.100,192.0.2.249,255.255.255.0,12h\n"


def test_stock_config_advertises_the_lan_address_and_is_healthy(router) -> None:
    result = router(STOCK, answering=[LAN])
    assert result.returncode == 0, result.stdout
    assert f"dhcp-dns={LAN}" in result.stdout


def test_stock_config_with_a_dead_resolver_is_still_unhealthy(router) -> None:
    result = router(STOCK, answering=[])
    assert result.returncode == 1
    assert f"resolver-{LAN}-answers-nothing" in result.stdout


def test_an_explicit_option_wins_over_the_lan_address(router) -> None:
    result = router(STOCK + f"dhcp-option=lan,6,{EXPLICIT},{LAN}\n", answering=[EXPLICIT])
    assert result.returncode == 0, result.stdout
    assert f"dhcp-dns={EXPLICIT}" in result.stdout


@pytest.mark.parametrize("line", ["dhcp-option=lan,6", "dhcp-option=lan,6,", "port=0"])
def test_a_config_that_really_advertises_nothing_is_unhealthy(router, line) -> None:
    result = router(STOCK + line + "\n", answering=[LAN])
    assert result.returncode == 1
    assert "dhcp-advertises-no-dns" in result.stdout
