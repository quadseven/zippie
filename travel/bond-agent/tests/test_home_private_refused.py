"""The bond reaches the internet, and nothing private.

Two layers. The first drives the real `up` and walks the chain it hands to
iptables-restore with a small reader, so it runs anywhere. The second loads the
same chain into a real kernel and tries to get past it: home is a container of
the deployed image with the deployed capabilities, its neighbours are network
namespaces. It needs passwordless sudo and docker, which the hosted Linux
runner has.

Expected verdicts come from the rule in deploy/oke/zippie-home/README.md, "What
the bond may reach". Addresses outside the bond network are range members
picked for the test, not real hosts.
"""

from __future__ import annotations

import importlib.util
import ipaddress
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

REPO = Path(__file__).resolve().parents[3]
HOME_SCRIPT = REPO / "home/bond-server/zippie_home.py"
MANIFEST = REPO / "deploy/oke/zippie-home/zippie-home.yaml"
ROUTER = "10.66.0.2"  # leak-guard-allow: test address, no real host
BOND = "10.66.0.0/24"  # leak-guard-allow: test address, no real host
SERVER = "10.66.0.1"  # leak-guard-allow: test address, no real host
INTERNET = "198.51.100.10"  # RFC 5737
CGNAT = str(ipaddress.ip_address("100.64.0.0") + 10)  # leak-guard-allow: test address, no real host
# The special-purpose ranges of RFC 6890, and multicast and above (RFC 5771).
# Written out here, not taken from the script, so losing one there turns red.
RANGES = [
    "0.0.0.0/8",
    "10.0.0.0/8",  # leak-guard-allow: a standard range
    "100.64.0.0/10",  # leak-guard-allow: a standard range
    "127.0.0.0/8",
    "169.254.0.0/16",
    "172.16.0.0/12",  # leak-guard-allow: a standard range
    "192.168.0.0/16",  # leak-guard-allow: a standard range
    "224.0.0.0/3",
]
EDGES = [str(ipaddress.ip_network(net)[i]) for net in RANGES for i in (0, -1)]
LAN_HOST = str(ipaddress.ip_network(RANGES[1])[10])


def _load():
    spec = importlib.util.spec_from_file_location("zippie_home_private_uut", HOME_SCRIPT)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture()
def up(tmp_path, monkeypatch):
    """Run the real `up` or `down`; returns the commands it ran."""
    monkeypatch.setenv("ZIPPIE_ALLOW_NONROOT", "1")
    monkeypatch.setenv("ZIPPIE_HOME_STATE", str(tmp_path / "state"))
    monkeypatch.setenv("ZIPPIE_HOME_WG_DIR", str(tmp_path / "wg"))
    mod = _load()
    mod.which = lambda name: None
    calls: list[tuple[list[str], str | None]] = []
    broken: set[str] = set()

    def fake_run(args, check=True, input_text=None):
        calls.append((list(args), input_text))
        # `-C` answers "not there", so the hook has to be inserted.
        failed = "-C" in args or args[0] in broken
        return SimpleNamespace(stdout="", stderr="", returncode=int(failed))

    mod.run = fake_run
    parse = mod.build_parser().parse_args
    init = parse(["init", "--public-endpoint", "home.zippie.test", "--ports", "51900"])
    assert init.func(init) == 0

    def go(cmd: str = "up", fail: str | None = None):
        calls.clear()
        broken.clear()
        if fail:
            broken.add(fail)
        args = parse([cmd])
        args.func(args)
        return calls

    go.calls = calls
    go.mod = mod
    return go


def _chain(calls) -> list[list[str]]:
    texts = [text for args, text in calls if args[0] == "iptables-restore"]
    assert len(texts) == 1, "`up` must load the IPv4 chain exactly once"
    return [ln.split()[2:] for ln in texts[0].splitlines() if ln.startswith("-A ")]


def _verdict(
    rules,
    src,
    dst,
    *,
    local=False,
    proto="tcp",
    port=443,
    icmp="echo-request",
    established=False,
    reply=False,
) -> str:
    """Walk the chain for one packet. An option it does not know is an error."""
    for rule in rules:
        assert len(rule) % 2 == 0, rule
        opts = dict(zip(rule[::2], rule[1::2]))
        target = opts.pop("-j")
        opts.pop("-m", None)
        hit = True
        for key, value in opts.items():
            if key == "-s":
                hit &= ipaddress.ip_address(src) in ipaddress.ip_network(value)
            elif key == "-d":
                hit &= ipaddress.ip_address(dst) in ipaddress.ip_network(value)
            elif key == "--ctstate":
                hit &= established and value == "ESTABLISHED"
            elif key == "--ctdir":
                hit &= reply and value == "REPLY"
            elif key == "-p":
                hit &= proto == value
            elif key == "--icmp-type":
                hit &= icmp == value
            elif key == "--dport":
                hit &= str(port) == value
            elif key == "--dst-type":
                hit &= local
            else:
                raise AssertionError(f"unknown option {key}")
        if hit:
            return target
    return "RETURN"


def test_everything_private_is_refused(up):
    rules = _chain(up())
    assert _verdict(rules, ROUTER, SERVER, local=True) == "DROP"
    # A public address this host holds is still this host.
    assert _verdict(rules, ROUTER, INTERNET, local=True) == "DROP"
    for dst in EDGES:
        assert _verdict(rules, ROUTER, dst) == "DROP", dst


def test_internet_path_probe_and_replies_go_on(up):
    rules = _chain(up())
    assert _verdict(rules, ROUTER, INTERNET) == "RETURN"
    assert _verdict(rules, ROUTER, SERVER, local=True, proto="icmp") == "RETURN"
    assert _verdict(rules, ROUTER, LAN_HOST, established=True, reply=True) == "RETURN"
    # A flow the bond opened itself is refused even when it is already known.
    assert _verdict(rules, ROUTER, LAN_HOST, established=True) == "DROP"
    # Only the server's own bond address answers a ping.
    assert _verdict(rules, ROUTER, LAN_HOST, proto="icmp") == "DROP"
    # RFC 792 type 13, any kind of ICMP that is not an echo request.
    other = _verdict(rules, ROUTER, SERVER, local=True, proto="icmp", icmp="timestamp-request")
    assert other == "DROP"


def test_only_udp_41641_passes_for_the_tailnet_clients_direct_path(up):
    # 41641 is the tailnet client's documented default port.
    rules = _chain(up())
    for dst, local in ((SERVER, True), (LAN_HOST, False)):
        assert _verdict(rules, ROUTER, dst, local=local, proto="udp", port=41641) == "RETURN"
        assert _verdict(rules, ROUTER, dst, local=local, proto="tcp", port=41641) == "DROP"
        for port in (53, 443, 41640, 41642):
            assert _verdict(rules, ROUTER, dst, local=local, proto="udp", port=port) == "DROP"


def test_the_chain_is_hooked_before_the_interface_comes_up(up):
    cmds = [args for args, _ in up()]
    hook = ["PREROUTING", "-i", "pb-home0", "-j", "ZIPPIE-PRIVATE"]
    hooked = cmds.index(["iptables", "-t", "mangle", "-I", *hook])
    raised = next(i for i, c in enumerate(cmds) if c[:2] == ["wg-quick", "up"])
    assert hooked < raised


@pytest.mark.parametrize("tool", ["iptables-restore", "iptables"])
def test_the_interface_is_kept_down_when_the_chain_cannot_be_installed(up, tool):
    with pytest.raises(SystemExit, match="kept down"):
        up(fail=tool)
    quick = [args[1] for args, _ in up.calls if args[0] == "wg-quick"]
    assert quick == ["down"]


@pytest.mark.parametrize("still_up", [False, True])
def test_down_removes_the_chain_only_once_the_interface_is_gone(up, still_up):
    up.mod._iface_up = lambda: still_up
    cmds = [args for args, _ in up("down")]
    removed = [i for i, c in enumerate(cmds) if c[0] == "iptables" and "-D" in c]
    assert bool(removed) is not still_up
    assert all(i > cmds.index(next(c for c in cmds if c[0] == "wg-quick")) for i in removed)


# ------------------------------------------------------------ real kernel ---

_IN_NS = """
import importlib.util, json, sys
spec = importlib.util.spec_from_file_location("uut", sys.argv[1])
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)
mod._refuse_private("10.66.0.1/24")  # leak-guard-allow: test address, no real host
"""
_LISTEN = """
import socket, sys, threading
def serve(port):
    s = socket.socket(socket.AF_INET6)
    s.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 0)
    s.bind(("::", port)); s.listen()
    print("ready", flush=True)
    while True: s.accept()[0].close()
for p in (443, 8790, 41641): threading.Thread(target=serve, args=(p,)).start()
"""
_DIAL = """
import json, socket, sys
out = []
for src, dst, port in json.loads(sys.argv[1]):
    try:
        socket.create_connection((dst, port), 2, (src, 0)).close(); out.append(True)
    except OSError: out.append(False)
print(json.dumps(out))
"""


_UDP_ECHO = """
import socket, threading
def serve(port):
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM); s.bind(("", port))
    print("ready", flush=True)
    while True: s.sendto(*s.recvfrom(64))
for p in (443, 41641): threading.Thread(target=serve, args=(p,)).start()
"""
_UDP_ASK = """
import json, socket, sys
out = []
for dst, port in json.loads(sys.argv[1]):
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM); s.settimeout(2)
    s.connect((dst, port)); s.send(b"x")
    try: out.append(s.recv(64) == b"x")
    except OSError: out.append(False)
print(json.dumps(out))
"""


def _deployed(pattern: str) -> str:
    """A value read out of the manifest, so the test cannot drift from it."""
    found = re.findall(pattern, MANIFEST.read_text(encoding="utf-8"), re.MULTILINE)
    assert len(found) == 1, pattern
    return found[0]


def _can_run_kernel() -> bool:
    if not sys.platform.startswith("linux"):
        return False
    if not shutil.which("sudo") or not shutil.which("docker"):
        return False
    return subprocess.run(["sudo", "-n", "true"], capture_output=True).returncode == 0


@pytest.fixture()
def kernel():
    """travel --pb-home0-- home --lan0-- far, each its own namespace."""
    if not _can_run_kernel():
        if os.environ.get("GITHUB_ACTIONS") and sys.platform.startswith("linux"):
            pytest.fail("the hosted runner must run the real-kernel test")
        pytest.skip("needs passwordless sudo and docker")
    tag = f"zp{os.getpid()}"
    travel, home, far = f"{tag}t", f"{tag}h", f"{tag}f"
    servers: list[subprocess.Popen] = []

    def sudo(*args: str) -> str:
        done = subprocess.run(["sudo", "-n", *args], capture_output=True, text=True)
        assert done.returncode == 0, (args[:8], done.stderr)
        return done.stdout

    def ns(name: str, *args: str) -> str:
        return sudo("ip", "netns", "exec", name, *args)

    def ip(name: str, line: str) -> None:
        sudo("ip", "-n", name, *line.split())

    try:
        for name in (travel, far):
            sudo("ip", "netns", "add", name)
            ip(name, "link set lo up")
        caps = re.findall(r"\w+", _deployed(r"^\s+add: \[(.*NET_ADMIN.*)\]$"))
        sudo(
            *("docker", "run", "-d", "--name", home, "--cap-drop", "ALL"),
            *(arg for cap in caps for arg in ("--cap-add", cap)),
            *("-v", f"{HOME_SCRIPT}:/zippie_home.py:ro"),
            *(_deployed(r"^\s+image: (alpine:\S+)$"), "sleep", "600"),
        )
        install = _deployed(r"^\s+(apk add .*) >/dev/null$")
        sudo("docker", "exec", home, *install.split())
        pid = sudo("docker", "inspect", "-f", "{{.State.Pid}}", home).strip()
        sudo("ip", "netns", "attach", home, pid)
        for scope in ("all", "default"):
            ns(home, "sysctl", "-qw", f"net.ipv6.conf.{scope}.disable_ipv6=0")
        ip(home, f"link add pb-home0 type veth peer name bond0 netns {travel}")
        ip(home, f"link add lan0 type veth peer name lan0 netns {far}")
        ip(home, f"addr add {SERVER}/24 dev pb-home0")
        ip(home, "addr add fd00:66::1/64 dev pb-home0 nodad")
        ip(home, f"addr add {CGNAT}/32 dev lo")
        ip(home, "addr add 198.51.100.1/24 dev lan0")
        ip(home, f"addr add {ipaddress.ip_address(LAN_HOST) + 1}/24 dev lan0")
        ip(travel, f"addr add {ROUTER}/24 dev bond0")
        ip(travel, "addr add fd00:66::2/64 dev bond0 nodad")
        ip(far, f"addr add {INTERNET}/24 dev lan0")
        ip(far, f"addr add {LAN_HOST}/24 dev lan0")
        for name, dev in ((home, "pb-home0"), (home, "lan0"), (travel, "bond0"), (far, "lan0")):
            ip(name, f"link set {dev} up")
        ip(travel, f"route add default via {SERVER}")
        ip(far, f"route add {BOND} via 198.51.100.1")
        ns(home, "sysctl", "-qw", "net.ipv4.ip_forward=1")
        for name in (home, far):
            for code, ports in ((_LISTEN, 3), (_UDP_ECHO, 2)):
                cmd = ["sudo", "-n", "ip", "netns", "exec", name, sys.executable, "-c", code]
                server = subprocess.Popen(cmd, stdout=subprocess.PIPE, text=True)
                servers.append(server)
                assert server.stdout is not None
                ready = [server.stdout.readline().strip() for _ in range(ports)]
                assert ready == ["ready"] * ports

        def guard() -> None:
            sudo("docker", "exec", home, "python3", "-c", _IN_NS, "/zippie_home.py")

        def dial(*tries: tuple[str, str, int]) -> list[bool]:
            return json.loads(ns(travel, sys.executable, "-c", _DIAL, json.dumps(tries)))

        def ask(*tries: tuple[str, int]) -> list[bool]:
            return json.loads(ns(travel, sys.executable, "-c", _UDP_ASK, json.dumps(tries)))

        yield SimpleNamespace(
            guard=guard,
            dial=dial,
            ask=ask,
            ping=lambda dst: ns(travel, "ping", "-c1", "-W2", dst),
            nat=lambda line: ns(home, "iptables", "-t", "nat", *line.split()),
        )
    finally:
        subprocess.run(["sudo", "-n", "docker", "rm", "-f", home], capture_output=True)
        for name in (travel, home, far):
            pids = subprocess.run(
                ["sudo", "-n", "ip", "netns", "pids", name], capture_output=True, text=True
            ).stdout.split()
            if pids:
                subprocess.run(["sudo", "-n", "kill", *pids], capture_output=True)
            subprocess.run(["sudo", "-n", "ip", "netns", "del", name], capture_output=True)
        for server in servers:
            server.wait(timeout=10)


def test_the_deployed_image_refuses_every_way_in_and_keeps_the_internet(kernel):
    # An address no host holds, as a cluster service has.
    service = str(ipaddress.ip_network(RANGES[1])[-2])
    kernel.nat(f"-A PREROUTING -d {service} -p tcp --dport 443 -j DNAT --to 198.51.100.10:443")
    private = [
        (ROUTER, SERVER, 443),
        (ROUTER, SERVER, 8790),
        (ROUTER, SERVER, 41641),
        (ROUTER, CGNAT, 443),
        (ROUTER, "198.51.100.1", 443),
        (ROUTER, LAN_HOST, 443),
        (ROUTER, service, 443),
        ("fd00:66::2", "fd00:66::1", 443),
    ]
    # Without the chain every one of them answers, or the refusals below prove nothing.
    assert kernel.dial(*private) == [True] * len(private)
    udp = [(SERVER, 443), (LAN_HOST, 443), (SERVER, 41641), (LAN_HOST, 41641)]
    assert kernel.ask(*udp) == [True] * 4

    kernel.guard()
    kernel.guard()  # a second `up` changes nothing
    assert kernel.dial(*private) == [False] * len(private)
    assert kernel.dial((ROUTER, INTERNET, 443)) == [True]
    assert kernel.ask(*udp) == [False, False, True, True]
    kernel.ping(SERVER)
