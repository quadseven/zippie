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
    assert all('iifname != { "pbz0" }' in text for text in texts), "answers are left alone"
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
# A file through the tunnel. It gives up after a while, as a stalled app would.
UPLOAD = """
import hashlib, os, socket, struct, sys
data = os.urandom(int(sys.argv[1]))
s = socket.create_connection(("192.0.2.2", 5001), 5)
s.settimeout(float(sys.argv[2]))
try:
    s.sendall(data)
    s.shutdown(socket.SHUT_WR)
    s.recv(1)
except socket.timeout:
    s.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
s.close()
print(hashlib.sha256(data).hexdigest())
"""
DOWNLOAD = """
import hashlib, socket
server = socket.create_server(("192.0.2.2", 5001))
print("ready", flush=True)
s, _ = server.accept()
s.settimeout(30)
size, digest = 0, hashlib.sha256()
try:
    while True:
        part = s.recv(65536)
        if not part:
            break
        size += len(part)
        digest.update(part)
except OSError:
    pass
print(size, digest.hexdigest())
"""
RULE = """
import sys
sys.path.insert(0, sys.argv[1])
from zippie import net
net._split_large_udp(int(sys.argv[2]), ["pbz0"])
"""


def _sudo(*args, **kwargs):
    kwargs.setdefault("check", True)
    return subprocess.run(["sudo", "-n", *args], capture_output=True, text=True, **kwargs)


def _kernel_cannot():
    """Newer kernels stop a rule at this mark, and the router's does not. The job that
    runs this file on an older kernel sets the variable, so there it is a failure."""
    why = f"kernel {os.uname().release} does not let a rule change the mark"
    if os.environ.get("ZIPPIE_OLD_KERNEL"):
        pytest.fail(why)
    pytest.skip(why)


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

        def kernel_takes_the_mark_off():
            """Some kernels stop a rule at a write to this field: ask a rule of our own."""
            table = (
                "table ip probe { chain p { type filter hook prerouting priority -400; "
                "ip length > 1263 ip frag-off set 0 counter; }; }"
            )
            nft = ("ip", "netns", "exec", router, "nft")
            _sudo(*nft, "-f", "-", input=table)
            arrived()
            seen = _sudo(*nft, "list", "table", "ip", "probe").stdout
            _sudo(*nft, "delete", "table", "ip", "probe")
            return "counter packets 0 " not in seen

        yield SimpleNamespace(
            dev=dev,
            far=far,
            inside=inside,
            arrived=arrived,
            split_over=split_over,
            kernel_takes_the_mark_off=kernel_takes_the_mark_off,
        )
    finally:
        for name in names:
            _sudo("ip", "netns", "del", name, check=False)


def test_a_real_router_passes_a_large_packet_that_must_not_be_split(road):
    """1312 bytes of UDP payload make a packet of 1340, as a VPN app with a tunnel of
    1280 sends. 1280 + 32 of WireGuard + 8 + 20."""
    small = {(41641, 100): 5}
    assert road.arrived() == small, "the router carries it by itself, so there is no fault"
    if not road.kernel_takes_the_mark_off():
        _kernel_cannot()
    road.split_over(MTU)
    road.split_over(MTU)
    assert road.arrived() == {(41641, 1312): 5, **small}, "HTTP/3 finds its own size"


@pytest.fixture
def wireguard(road):
    """A WireGuard tunnel of 1280 from the device to the far end, across the router."""
    if not road.kernel_takes_the_mark_off():
        _kernel_cannot()
    if not shutil.which("wg") or _sudo("modprobe", "wireguard", check=False).returncode:
        if os.environ.get("ZIPPIE_OLD_KERNEL"):
            pytest.fail("needs wireguard-tools and the kernel's WireGuard")
        pytest.skip("needs wireguard-tools and the kernel's WireGuard")

    def wg(*args, **kwargs):
        return subprocess.run(
            ["wg", *args], check=True, capture_output=True, text=True, **kwargs
        ).stdout.strip()

    ends = {road.dev: "192.0.2.1", road.far: "192.0.2.2"}
    private = {name: wg("genkey") for name in ends}
    public = {name: wg("pubkey", input=key) for name, key in private.items()}
    for name, address in ends.items():
        peer = road.far if name == road.dev else road.dev
        _sudo("ip", "-n", name, "link", "add", "wg0", "type", "wireguard")
        dial = ("endpoint", "203.0.113.2:41641") if name == road.dev else ()
        port = () if name == road.dev else ("listen-port", "41641")
        _sudo("ip", "netns", "exec", name, "wg", "set", "wg0", *port, "private-key", "/dev/stdin",
              "peer", public[peer], "allowed-ips", "192.0.2.0/24", *dial,
              input=private[name])  # fmt: skip
        _sudo("ip", "-n", name, "addr", "add", f"{address}/24", "dev", "wg0")
        _sudo("ip", "-n", name, "link", "set", "wg0", "mtu", "1280", "up")
    # The kernel's own client lets its packets be split. A phone's app marks them and
    # may ignore the ICMP message, so the device does both.
    app = """table ip app {
      chain out { type filter hook output priority 0; udp dport 41641 ip frag-off set 0x4000; }
      chain in { type filter hook input priority 0; icmp type destination-unreachable drop; }
    }"""
    _sudo("ip", "netns", "exec", road.dev, "nft", "-f", "-", input=app)
    # A stalled sender must not find a smaller size by itself.
    _sudo("ip", "netns", "exec", road.dev, "sysctl", "-qw", "net.ipv4.tcp_mtu_probing=0")

    def upload(size, patience):
        """(bytes that arrived, whether they are the file)"""
        with subprocess.Popen(
            ["sudo", "-n", *road.inside(road.far, DOWNLOAD)], stdout=subprocess.PIPE, text=True
        ) as server:
            assert server.stdout.readline() == "ready\n"
            sent = _sudo(*road.inside(road.dev, UPLOAD, str(size), str(patience))).stdout.strip()
            count, digest = server.communicate(timeout=60)[0].split()
        return int(count), digest == sent

    return upload


def test_a_wireguard_client_moves_a_large_file_behind_the_router(road, wireguard):
    """The connection itself opens without the rule, since its packets are small. That is
    what makes the fault look like a slow network."""
    size = 20 * 1024 * 1024
    # A small file is through at once, so a slow machine is not what stops the large one.
    assert wireguard(100, 10) == (100, True)
    assert wireguard(size, 10) == (0, False), "the file passes by itself, so there is no fault"
    road.split_over(MTU)
    assert wireguard(size, 60) == (size, True)
