"""After a start of the router, devices wait for the bond, and never for long."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[3]
SCRIPT = REPO / "travel/gl-mt3000/boot-wait.sh"
INIT = REPO / "travel/gl-mt3000/zippie.init"
DEPLOY = REPO / "scripts/deploy-openwrt.sh"
PHONE = "00:00:5e:00:53:01"  # leak-guard-allow: RFC 7042 documentation MAC
LAPTOP = "00:00:5e:00:53:02"  # leak-guard-allow: RFC 7042 documentation MAC


class Router:
    """The real script against commands of our own. Its `sleep` moves the clock."""

    def __init__(self, tmp: Path):
        self.tmp = tmp
        self.bin = tmp / "bin"
        self.bin.mkdir()
        self.uptime = tmp / "uptime"
        self.phones = tmp / "relay-phones"
        self.status = tmp / "status.json"
        self.carrying = tmp / "carrying.sh"
        self.syslog = tmp / "syslog"
        self.nft = tmp / "nft.log"
        self.syslog.touch()
        self.nft.touch()
        self.never = 10**6
        self.uplink = self.bond = self.portal = self.never
        self.started(60)
        self._defaults = {
            "logger": f'echo "$@" >> "{self.syslog}"',
            "nft": f'echo "$(up) $*" >> "{self.nft}"; [ "$1" != -f ] || cat >> "{self.nft}"',
            "sleep": f'echo "$(($(up) + $1)).00 1.00" > "{self.uptime}"',
            "up": f'read -r _u _ < "{self.uptime}"; echo "${{_u%%.*}}"',
        }
        for name, body in self._defaults.items():
            self.stub(name, body)

    def stub(self, name: str, body: str) -> None:
        path = self.bin / name
        path.write_text(f"#!/bin/sh\n{body}\n")
        path.chmod(0o755)

    def _uses_default_stub(self, name: str, expected_body: str) -> bool:
        path = self.bin / name
        return path.exists() and path.read_text() == f"#!/bin/sh\n{expected_body}\n"

    def started(self, seconds: int) -> None:
        self.uptime.write_text(f"{seconds}.00 1.00\n")

    def run(self, what: str) -> int:
        """The uptime at which the script came back."""
        default_ip = (
            f"[ $(up) -lt {self.uplink} ] || echo default via 198.51.100.1 dev up0 metric 20\n"
            f"[ $(up) -lt {self.bond} ] || echo default dev pbz0 metric 1"
        )
        default_ubus = f"[ $(up) -lt {self.portal} ] || echo '\"portal\": true,'"
        self.stub("ip", default_ip)
        self.stub("ubus", default_ubus)
        self.carrying.write_text(
            f'any_leg_carrying() {{ read -r _tc _ < "{self.uptime}"; '
            f'[ "${{_tc%%.*}}" -ge {self.bond} ]; }}\n'
        )
        funcs: list[str] = ['timeout() { shift; "$@"; }']
        if self._uses_default_stub("logger", self._defaults["logger"]):
            funcs.append(f'logger() {{ echo "$@" >> "{self.syslog}"; }}')
        if self._uses_default_stub("nft", self._defaults["nft"]):
            funcs.append(
                "nft() {\n"
                f'  read -r _tn _ < "{self.uptime}"\n'
                f'  printf "%s %s\\n" "${{_tn%%.*}}" "$*" >> "{self.nft}"\n'
                '  if [ "${1:-}" = -f ]; then\n'
                "    while IFS= read -r _tl; do\n"
                f'      printf "%s\\n" "$_tl" >> "{self.nft}"\n'
                "    done\n"
                "  fi\n"
                "}"
            )
        if self._uses_default_stub("sleep", self._defaults["sleep"]):
            funcs.append(
                "sleep() {\n"
                f'  read -r _ts _ < "{self.uptime}"\n'
                f'  printf "%s.00 1.00\\n" "$((${{_ts%%.*}} + $1))" > "{self.uptime}"\n'
                "}"
            )
        if self._uses_default_stub("ip", default_ip):
            funcs.append(
                "ip() {\n"
                f'  read -r _ti _ < "{self.uptime}"\n'
                '  _ti="${_ti%%.*}"\n'
                f'  [ "$_ti" -lt {self.uplink} ] || echo default via 198.51.100.1 dev up0 metric 20\n'
                f'  [ "$_ti" -lt {self.bond} ] || echo default dev pbz0 metric 1\n'
                "}"
            )
        if self._uses_default_stub("ubus", default_ubus):
            funcs.append(
                "ubus() {\n"
                f'  read -r _tb _ < "{self.uptime}"\n'
                f'  [ "${{_tb%%.*}}" -lt {self.portal} ] || echo \'"portal": true,\'\n'
                "}"
            )
        env = dict(
            os.environ,
            PATH=f"{self.bin}:{os.environ['PATH']}",
            ZIPPIE_BOOT_WAIT_UPTIME=str(self.uptime),
            ZIPPIE_BOOT_WAIT_PHONES=str(self.phones),
            ZIPPIE_BOOT_WAIT_STATUS=str(self.status),
            ZIPPIE_CARRYING_LIB=str(self.carrying),
        )
        harness = "\n".join(funcs) + '\n_test_script="$1"\nshift\n. "$_test_script"\n'
        subprocess.run(
            ["sh", "-c", harness, "sh", str(SCRIPT), what], env=env, check=True, timeout=60
        )
        return int(self.uptime.read_text().split(".")[0])

    def leases(self) -> list[tuple[int, int]]:
        """(uptime, seconds) of each renewal for the devices' own network."""
        out, at = [], 0
        for line in self.nft.read_text().splitlines():
            if line.endswith(" -f -"):
                at = int(line.split()[0])
            elif found := re.search(r'"br-lan" timeout (\d+)s', line):
                out.append((at, int(found.group(1))))
        return out

    def is_open(self) -> bool:
        return self.nft.read_text().splitlines()[-1].endswith("delete table inet zippie_boot_wait")


@pytest.fixture
def router(tmp_path):
    return Router(tmp_path)


def test_devices_wait_until_the_bond_carries(router):
    router.uplink, router.bond = 65, 80
    assert router.run("boot") == 80
    assert router.is_open()
    assert "the bond carries" in router.syslog.read_text()


def test_they_wait_45_seconds_at_most_from_the_uplink_on(router):
    router.uplink = 90
    assert router.run("boot") == 90 + 45
    assert router.is_open()
    assert "the time is over" in router.syslog.read_text()


def test_a_sign_in_page_ends_it(router):
    router.uplink, router.portal = 65, 70
    assert router.run("boot") == 70
    assert router.is_open()


def test_without_an_uplink_it_gives_up(router):
    assert router.run("boot") == 60 + 300
    assert router.is_open()


def test_the_kernel_opens_the_way_when_the_script_dies(router):
    router.uplink = 65
    router.run("boot")
    leases = router.leases()
    assert len(leases) > 40
    assert all(0 < seconds <= 15 for _at, seconds in leases)
    assert max(at + seconds for at, seconds in leases) == 65 + 45


def test_a_start_by_hand_later_makes_nobody_wait(router):
    router.started(4000)
    router.uplink = 0
    assert router.run("boot") == 4000
    assert router.nft.read_text() == ""


def test_it_ends_when_somebody_opens_the_way_by_hand(router):
    # `nft delete table` as in the runbook: the next renewal finds no set.
    router.stub("nft", '[ "$1" != -f ] || [ "$(up)" -lt 70 ]')
    router.uplink = 65
    assert router.run("boot") == 70


def test_a_router_that_cannot_do_it_goes_on_as_before(router):
    router.stub("nft", "exit 1")
    router.uplink = 0
    assert router.run("boot") == 60
    assert "devices do not wait" in router.syslog.read_text()


def test_the_relay_phones_are_learned_once_and_left_out(router):
    router.status.write_text(
        json.dumps({"paths": [{"relay_endpoint": "192.0.2.10:51999"}, {"relay_endpoint": ""}]})
    )
    neighbours = (
        f"192.0.2.100 dev br-lan lladdr {LAPTOP} STALE\n"
        f"192.0.2.10 dev br-lan lladdr {PHONE} REACHABLE"
    )
    stub = router.stub
    router.stub = lambda name, body: stub(name, f"echo '{neighbours}'" if name == "ip" else body)
    router.run("phones")
    assert router.phones.read_text() == PHONE + "\n"
    first = router.phones.stat().st_ino
    router.run("phones")
    assert router.phones.stat().st_ino == first, "flash is written only for a new phone"

    router.stub = stub
    router.uplink = 65
    router.run("boot")
    rules = router.nft.read_text()
    assert rules.index(f"ether saddr {PHONE} accept") < rules.index("reject")


def test_the_service_starts_it_beside_itself_and_not_in_safe_mode():
    init = INIT.read_text()
    boot = re.search(r"^boot\(\) \{(.*?)^\}", init, re.DOTALL | re.MULTILINE).group(1)
    guarded = re.search(
        r'if \[ ! -e "\$ZIPPIE_SAFE_MODE_FILE" \]; then(.*?)\n  fi', boot, re.DOTALL
    )
    assert "boot_wait" in guarded.group(1)
    assert boot.count("boot_wait") == 1 and init.count("boot_wait\n") == 1
    assert re.search(r'"\$BOOT_WAIT" boot .*&$', init, re.MULTILINE)


def test_the_deploy_ships_it():
    deploy = DEPLOY.read_text()
    assert re.search(r"HELPER_SCRIPTS=\([^)]*\bboot-wait\.sh", deploy)
    assert "boot-wait" in re.search(r"CRON_OURS='(.*)'", deploy).group(1)
    assert re.search(r"echo '.*/etc/zippie/boot-wait\.sh phones .*'", deploy)


def _sudo(*args, check=True, **kwargs):
    return subprocess.run(
        ["sudo", "-n", *args], capture_output=True, text=True, check=check, **kwargs
    )


def _cannot(why):
    """The hosted runner can, so a skip there would hide that nothing was proven."""
    if os.environ.get("GITHUB_ACTIONS"):
        pytest.fail(why)
    pytest.skip(why)


@pytest.fixture
def house():
    """device -- router, with an uplink and a tunnel beside each other: real rules."""
    if sys.platform != "linux" or not (shutil.which("sudo") and shutil.which("nft")):
        _cannot("needs Linux, sudo and nft")
    if _sudo("ip", "netns", "list", check=False).returncode:
        _cannot("may not make network namespaces")
    tag = f"w{os.getpid() % 100000}"
    router = f"{tag}r"
    ends = {
        "dev": ("br-lan", "192.0.2"),
        "far": ("up0", "198.51.100"),
        "bond": ("pbz0", "203.0.113"),
    }
    try:
        _sudo("ip", "netns", "add", router)
        for end, (iface, net) in ends.items():
            name = tag + end
            _sudo("ip", "netns", "add", name)
            _sudo("ip", "link", "add", iface, "netns", router, "type", "veth",
                  "peer", "name", "eth0", "netns", name)  # fmt: skip
            _sudo("ip", "-n", router, "addr", "add", f"{net}.1/24", "dev", iface)
            _sudo("ip", "-n", name, "addr", "add", f"{net}.2/24", "dev", "eth0")
            _sudo("ip", "-n", router, "link", "set", iface, "up")
            _sudo("ip", "-n", name, "link", "set", "eth0", "up")
            _sudo("ip", "-n", name, "route", "add", "default", "via", f"{net}.1")
        _sudo("ip", "-n", tag + "dev", "link", "set", "eth0", "address", PHONE)
        _sudo("ip", "netns", "exec", router, "sysctl", "-qw", "net.ipv4.ip_forward=1")
        yield tag
    finally:
        for name in (router, *(tag + end for end in ends)):
            _sudo("ip", "netns", "del", name, check=False)


def test_a_real_kernel_refuses_the_uplink_alone_and_opens_by_itself(house, tmp_path):
    def reaches(host):
        ping = ("ping", "-c", "1", "-W", "1", host)
        return _sudo("ip", "netns", "exec", house + "dev", *ping, check=False).returncode == 0

    def script(lines, phones=""):
        """The script's own functions, without its last lines that start it."""
        (tmp_path / "phones").write_text(phones)
        body = SCRIPT.read_text().split('case "${1:-}" in')[0]
        run = f"ZIPPIE_BOOT_WAIT_PHONES={tmp_path / 'phones'}\n{body}\n{lines}"
        done = _sudo("ip", "netns", "exec", f"{house}r", "sh", "-c", run)
        assert done.stderr == ""

    assert reaches("198.51.100.2") and reaches("203.0.113.2")
    script("refuse && renew 15 && renew 15 && refuse && renew 15")
    assert not reaches("198.51.100.2"), "beside the tunnel"
    assert reaches("203.0.113.2"), "through the tunnel"
    script("refuse && renew 15", phones=PHONE + "\n")
    assert reaches("198.51.100.2"), "a relay phone is left out"
    script("refuse && renew 15 && renew 4")
    assert not reaches("198.51.100.2")
    # `renew 4` expires after four seconds; retain two seconds of kernel slack.
    deadline = time.monotonic() + 6
    while not reaches("198.51.100.2"):
        assert time.monotonic() < deadline, "nobody renewed it"
        time.sleep(0.1)
    script("refuse && renew 15 && open_up")
    assert reaches("198.51.100.2")
