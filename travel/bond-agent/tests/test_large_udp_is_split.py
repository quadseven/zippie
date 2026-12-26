"""A large UDP packet that must not be split still gets through the bond (#851)."""

from __future__ import annotations

import ast
import logging
import os
import shutil
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from zippie import net

AGENT = Path(__file__).resolve().parents[1]
MTU = 1263  # the smallest leg's 1280 without the frame header


@pytest.fixture
def calls(monkeypatch):
    seen = []

    def run(cmd, check=False, input_text=None, **_kwargs):
        seen.append((cmd, input_text))
        return SimpleNamespace(returncode=seen_rc.get(cmd[0], 0), stdout="", stderr="no nft")

    seen_rc = {}
    monkeypatch.setattr(net, "run", run)
    monkeypatch.setattr(net, "_fw_applied", None)
    return SimpleNamespace(seen=seen, rc=seen_rc)


def _nft(calls):
    return [(cmd, text) for cmd, text in calls.seen if cmd[0] == "nft"]


def test_the_rule_follows_the_tunnel_and_goes_with_the_firewall(calls):
    net.ensure_firewall(["pbz0"], split_over=1263)
    net.ensure_firewall(["pbz0"], split_over=1263)
    assert len(_nft(calls)) == 1, "an unchanged rule is not written again"
    net.ensure_firewall(["pbz0"], split_over=1251)
    net.ensure_firewall(["pbz0"], split_over=1251, force=True)
    texts = [text for _cmd, text in _nft(calls)]
    assert ["ip length > 1251" in text for text in texts] == [False, True, True]
    net.clear_firewall()
    assert _nft(calls)[-1][0] == ["nft", "delete", "table", "ip", "zippie_split"]


def test_route_mode_writes_no_rule(calls):
    net.ensure_firewall(["pb0", "pb1"])
    assert not _nft(calls)


def test_a_router_that_cannot_do_it_says_so_once(calls, caplog, monkeypatch):
    monkeypatch.setattr(net, "_split_warned", False)
    calls.rc["nft"] = 127
    with caplog.at_level(logging.WARNING):
        for _ in range(3):
            net.ensure_firewall(["pbz0"], split_over=1263, force=True)
    assert sum("large UDP" in r.message for r in caplog.records) == 1
    assert any(cmd[0] == "iptables" for cmd, _ in calls.seen), "the rest is still set"


SEND = """
import socket, sys
s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
s.setsockopt(socket.IPPROTO_IP, 10, 3)  # IP_MTU_DISCOVER, PROBE: mark it, ignore ICMP
s.bind(("198.51.100.2", 0))
for port, size in ((41641, 1312), (41641, 100), (443, 1312)):
    for _ in range(5):
        s.sendto(bytes([port % 256]) + bytes(size - 1), ("203.0.113.2", port))
"""
RECEIVE = """
import collections, select, socket
socks = []
for port in (41641, 443):
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.bind(("203.0.113.2", port))
    socks.append(s)
print("ready", flush=True)
got = collections.Counter()
while True:
    ready, _, _ = select.select(socks, [], [], 2)
    if not ready:
        break
    for s in ready:
        got[(s.getsockname()[1], len(s.recv(65535)))] += 1
print(dict(got))
"""
RULE = """
import sys
sys.path.insert(0, sys.argv[1])
from zippie import net
net._split_large_udp(int(sys.argv[2]))
"""


def _sudo(*args, **kwargs):
    kwargs.setdefault("check", True)
    return subprocess.run(["sudo", "-n", *args], capture_output=True, text=True, **kwargs)


def _cannot(why):
    """The hosted runner can, so a skip there would hide that nothing was proven."""
    if os.environ.get("GITHUB_ACTIONS"):
        pytest.fail(why)
    pytest.skip(why)


@pytest.fixture
def road():
    """device -- router -- far end, three network namespaces with a real kernel between."""
    if sys.platform != "linux" or not (shutil.which("sudo") and shutil.which("nft")):
        _cannot("needs Linux, sudo and nft")
    if _sudo("ip", "netns", "list", check=False).returncode:
        _cannot("may not make network namespaces")
    tag = f"z{os.getpid() % 100000}"
    dev, router, far = (f"{tag}{end}" for end in "drf")
    names = (dev, router, far)
    try:
        for name in names:
            _sudo("ip", "netns", "add", name)
        for end, ours, iface in ((dev, "198.51.100", "lan0"), (far, "203.0.113", "pbz0")):
            _sudo("ip", "link", "add", iface, "netns", router, "type", "veth",
                  "peer", "name", "eth0", "netns", end)  # fmt: skip
            _sudo("ip", "-n", router, "addr", "add", f"{ours}.1/24", "dev", iface)
            _sudo("ip", "-n", end, "addr", "add", f"{ours}.2/24", "dev", "eth0")
            _sudo("ip", "-n", router, "link", "set", iface, "up")
            _sudo("ip", "-n", end, "link", "set", "eth0", "up")
            _sudo("ip", "-n", end, "route", "add", "default", "via", f"{ours}.1")
        _sudo("ip", "-n", router, "link", "set", "pbz0", "mtu", str(MTU))
        _sudo("ip", "netns", "exec", router, "sysctl", "-qw", "net.ipv4.ip_forward=1")

        def inside(name, code, *args):
            return ["ip", "netns", "exec", name, sys.executable, "-c", code, *args]

        def arrived() -> dict:
            with subprocess.Popen(
                ["sudo", "-n", *inside(far, RECEIVE)], stdout=subprocess.PIPE, text=True
            ) as receiver:
                # It ends by itself two seconds after the last packet.
                assert receiver.stdout.readline() == "ready\n"
                _sudo(*inside(dev, SEND))
                return ast.literal_eval(receiver.communicate(timeout=20)[0])

        def split_over(mtu):
            said = _sudo(*inside(router, RULE, str(AGENT), str(mtu))).stderr
            assert said == "", "the agent's own warning"

        def state():
            """What each hook saw, and which way to write the rule works here."""

            def nft(text):
                return _sudo("ip", "netns", "exec", router, "nft", "--debug=netlink", "-f", "-",
                             input=text, check=False)  # fmt: skip

            big = "ip protocol udp ip length > 1263"
            marked = f"{big} ip frag-off & 0x4000 != 0"
            looks = [_sudo("uname", "-r").stdout, _sudo("nft", "--version").stdout]
            tries = {
                "as shipped": ("-150", f"{marked} udp dport != 443 ip frag-off set 0"),
                "no port": ("-150", f"{big} ip frag-off set 0"),
                "raw bits": ("-150", f"{big} @nh,48,16 set 0"),
                "very early": ("-450", f"{big} ip frag-off set 0"),
                "in forward": (None, f"{big} ip frag-off set 0"),
            }
            for name, (priority, rule) in tries.items():
                hook = f"prerouting priority {priority}" if priority else "forward priority 0"
                _sudo("ip", "netns", "exec", router, "nft", "flush", "ruleset")
                done = nft(
                    f"table ip t {{\n chain a {{ type filter hook {hook}; counter {rule} counter; }}\n"
                    f" chain b {{ type filter hook prerouting priority -100; {big} counter; {marked} counter; }}\n"
                    f" chain c {{ type filter hook forward priority 10; {big} counter; {marked} counter; }}\n"
                    f" chain d {{ type filter hook postrouting priority 10; {big} counter; {marked} counter; }}\n"
                    "}\n"
                )
                looks += [f"== {name}: {arrived()}", done.stdout + done.stderr]
                looks.append(_sudo("ip", "netns", "exec", router, "nft", "list", "ruleset").stdout)
            return "\n".join(looks)

        yield arrived, split_over, state
    finally:
        for name in names:
            _sudo("ip", "netns", "del", name, check=False)


def test_a_real_router_passes_a_large_packet_that_must_not_be_split(road):
    """1312 bytes of UDP payload make a packet of 1340, as a VPN app with a tunnel of
    1280 sends. 1280 + 32 of WireGuard + 8 + 20."""
    arrived, split_over, state = road
    small = {(41641, 100): 5}
    assert arrived() == small, "the router carries it by itself, so there is no fault"
    split_over(MTU)
    split_over(MTU)
    assert arrived() == {(41641, 1312): 5, **small}, state()  # HTTP/3 finds its own size
