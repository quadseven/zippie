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
ROUTER = "10.99.30.11"  # leak-guard-allow: test address, no real host
BOND = "10.99.30.0/24"  # leak-guard-allow: test address, no real host
SERVER = "10.99.30.1"  # leak-guard-allow: test address, no real host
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
    net = ["--network", BOND, "--server-address", f"{SERVER}/24"]
    init = parse(["init", "--public-endpoint", "home.zippie.test", "--ports", "51900", *net])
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
    texts = [
        text for args, text in calls if args[0] == "iptables-restore" and "ZIPPIE-PRIVATE" in text
    ]
    assert len(texts) == 1, "`up` must load the IPv4 chain exactly once"
    return [ln.split()[2:] for ln in texts[0].splitlines() if ln.startswith("-A ")]


def _in(address: str, net: str) -> bool:
    return ipaddress.ip_address(address) in ipaddress.ip_network(net)


# One predicate per iptables option the chain uses, given the option's value.
_MATCH = {
    "-s": lambda pkt, value: _in(pkt.src, value),
    "-d": lambda pkt, value: _in(pkt.dst, value),
    "--ctstate": lambda pkt, value: pkt.established and value == "ESTABLISHED",
    "--ctdir": lambda pkt, value: pkt.reply and value == "REPLY",
    "-p": lambda pkt, value: pkt.proto == value,
    "--icmp-type": lambda pkt, value: pkt.icmp == value,
    "--dport": lambda pkt, value: str(pkt.port) == value,
    "--dst-type": lambda pkt, value: pkt.local and value == "LOCAL",
}
_PACKET = {
    "local": False,
    "proto": "tcp",
    "port": 443,
    "icmp": "echo-request",
    "established": False,
    "reply": False,
}


def _verdict(rules, src, dst, **fields) -> str:
    """Walk the chain for one packet. An option it does not know is a KeyError."""
    assert fields.keys() <= _PACKET.keys()
    pkt = SimpleNamespace(src=src, dst=dst, **{**_PACKET, **fields})
    for rule in rules:
        assert len(rule) % 2 == 0, rule
        # strict= needs Python 3.10, the router's is 3.9; the line above stands in.
        opts = dict(zip(rule[::2], rule[1::2]))  # noqa: B905
        target = opts.pop("-j")
        opts.pop("-m", None)
        if all(_MATCH[key](pkt, value) for key, value in opts.items()):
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


@pytest.mark.parametrize("tool", ["ip6tables-restore", "ip6tables"])
def test_a_failing_ip6tables_does_not_cost_the_bond(up, capsys, tool):
    # README, "What the bond may reach": a failing IPv6 chain is only logged.
    calls = up(fail=tool)
    assert ["wg-quick", "up"] in [args[:2] for args, _ in calls]
    assert "no IPv6 refusal" in capsys.readouterr().err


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
mod._refuse_private("10.99.30.1/24")  # leak-guard-allow: test address, no real host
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


_ASK_TOS = """
import json, socket, sys
out = []
for tos in json.loads(sys.argv[2]):
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM); s.settimeout(2)
    s.setsockopt(socket.IPPROTO_IP, socket.IP_TOS, tos)
    s.setsockopt(socket.IPPROTO_IP, 13, 1)  # IP_RECVTOS
    s.connect((sys.argv[1], 443)); s.send(b"x")
    out.append(s.recvmsg(64, 64)[1][0][2][0])
print(json.dumps(out))
"""
# Both ends are made in home's namespace, so their packets cross its loopback, as they
# do between WireGuard and the transport. Moving one away leaves its socket here.
_WIREGUARD = """
set -e; umask 077; cd /tmp
for n in a b; do wg genkey > $n; ip link add wg$n type wireguard; done
wg set wga listen-port 51821 private-key a peer $(wg pubkey < b) \\
  allowed-ips 0.0.0.0/0 endpoint 127.0.0.1:51822
wg set wgb listen-port 51822 private-key b peer $(wg pubkey < a) \\
  allowed-ips 0.0.0.0/0 endpoint 127.0.0.1:51821
ip addr add 192.0.2.1/24 dev wgb; ip link set wgb up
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


class _Lab:
    """travel --pb-home0-- home --lan0-- far. Home is a container, the others
    are network namespaces."""

    def __init__(self) -> None:
        tag = f"zp{os.getpid()}"
        self.travel, self.home, self.far = f"{tag}t", f"{tag}h", f"{tag}f"
        self.servers: list[subprocess.Popen] = []

    def sudo(self, *args: str) -> str:
        done = subprocess.run(["sudo", "-n", *args], capture_output=True, text=True)
        assert done.returncode == 0, (args[:8], done.stderr)
        return done.stdout

    def ns(self, name: str, *args: str) -> str:
        return self.sudo("ip", "netns", "exec", name, *args)

    def ip(self, name: str, *lines: str) -> None:
        for line in lines:
            self.sudo("ip", "-n", name, *line.split())

    def start_home(self) -> None:
        caps = re.findall(r"\w+", _deployed(r"^\s+add: \[(.*NET_ADMIN.*)\]$"))
        self.sudo(
            *("docker", "run", "-d", "--name", self.home, "--cap-drop", "ALL"),
            *(arg for cap in caps for arg in ("--cap-add", cap)),
            *("-v", f"{HOME_SCRIPT}:/zippie_home.py:ro"),
            *(_deployed(r"^\s+image: (alpine:\S+)$"), "sleep", "600"),
        )
        install = _deployed(r"^\s+(apk add .*) >/dev/null$")
        self.sudo("docker", "exec", self.home, *install.split())
        pid = self.sudo("docker", "inspect", "-f", "{{.State.Pid}}", self.home).strip()
        self.sudo("ip", "netns", "attach", self.home, pid)

    def wire(self) -> None:
        for name in (self.travel, self.far):
            self.sudo("ip", "netns", "add", name)
            self.ip(name, "link set lo up")
        self.start_home()
        for key in ("ipv6.conf.all.disable_ipv6=0", "ipv6.conf.default.disable_ipv6=0"):
            self.ns(self.home, "sysctl", "-qw", f"net.{key}")
        self.ns(self.home, "sysctl", "-qw", "net.ipv4.ip_forward=1")
        self.ip(
            self.home,
            f"link add pb-home0 type veth peer name bond0 netns {self.travel}",
            f"link add lan0 type veth peer name lan0 netns {self.far}",
            f"addr add {SERVER}/24 dev pb-home0",
            "addr add fd00:66::1/64 dev pb-home0 nodad",
            f"addr add {CGNAT}/32 dev lo",
            "addr add 198.51.100.1/24 dev lan0",
            f"addr add {ipaddress.ip_address(LAN_HOST) + 1}/24 dev lan0",
            "link set pb-home0 up",
            "link set lan0 up",
        )
        self.ip(
            self.travel,
            f"addr add {ROUTER}/24 dev bond0",
            "addr add fd00:66::2/64 dev bond0 nodad",
            "link set bond0 up",
            f"route add default via {SERVER}",
        )
        self.ip(
            self.far,
            f"addr add {INTERNET}/24 dev lan0",
            f"addr add {LAN_HOST}/24 dev lan0",
            "link set lan0 up",
            # src: an unbound UDP socket answers from the route's own source address.
            f"route add {BOND} via 198.51.100.1 src {LAN_HOST}",
        )

    def serve(self, name: str, code: str, ports: int) -> None:
        cmd = ["sudo", "-n", "ip", "netns", "exec", name, sys.executable, "-c", code]
        server = subprocess.Popen(cmd, stdout=subprocess.PIPE, text=True)
        self.servers.append(server)
        assert server.stdout is not None
        ready = [server.stdout.readline().strip() for _ in range(ports)]
        assert ready == ["ready"] * ports

    def guard(self) -> None:
        self.sudo("docker", "exec", self.home, "python3", "-c", _IN_NS, "/zippie_home.py")

    def dial(self, *tries: tuple[str, str, int]) -> list[bool]:
        return json.loads(self.ns(self.travel, sys.executable, "-c", _DIAL, json.dumps(tries)))

    def ask(self, *tries: tuple[str, int]) -> list[bool]:
        return json.loads(self.ns(self.travel, sys.executable, "-c", _UDP_ASK, json.dumps(tries)))

    def count_marked(self, name: str) -> int:
        """Packets with ECT(1) that arrived in this namespace since the first call."""
        rule = "INPUT -p udp -m tos --tos 0x01/0x03".split()
        tool = ("iptables", "-t", "mangle")
        rows = self.ns(name, *tool, "-nvxL", "INPUT").splitlines()
        listed = [row for row in rows if "0x01/0x03" in row]
        if not listed:
            self.ns(name, *tool, "-A", *rule)
            return 0
        return int(listed[0].split()[0])

    def close(self) -> None:
        def quiet(*args: str) -> str:
            return subprocess.run(["sudo", "-n", *args], capture_output=True, text=True).stdout

        for name in (self.travel, self.home, self.far):
            pids = quiet("ip", "netns", "pids", name).split()
            if pids:
                quiet("kill", *pids)
            quiet("ip", "netns", "del", name)
        quiet("docker", "rm", "-f", self.home)
        for server in self.servers:
            server.wait(timeout=10)


@pytest.fixture()
def kernel():
    if not _can_run_kernel():
        if os.environ.get("GITHUB_ACTIONS") and sys.platform.startswith("linux"):
            pytest.fail("the hosted runner must run the real-kernel test")
        pytest.skip("needs passwordless sudo and docker")
    lab = _Lab()
    try:
        lab.wire()
        for name in (lab.home, lab.far):
            lab.serve(name, _LISTEN, 3)
            lab.serve(name, _UDP_ECHO, 2)
        yield lab
    finally:
        lab.close()


def test_the_deployed_image_refuses_every_way_in_and_keeps_the_internet(kernel):
    # An address no host holds, as a cluster service has.
    service = str(ipaddress.ip_network(RANGES[1])[-2])
    dnat = f"-A PREROUTING -d {service} -p tcp --dport 443 -j DNAT --to 198.51.100.10:443"
    kernel.ns(kernel.home, "iptables", "-t", "nat", *dnat.split())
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
    kernel.ns(kernel.travel, "ping", "-c1", "-W2", SERVER)


def test_a_real_kernel_marks_the_answers_of_a_marked_connection(kernel):
    """See test_first_in_line.py for what the mark is for."""
    kernel.count_marked(kernel.far)
    # The host that answers from the address it was asked on; see `wire`.
    ask = (sys.executable, "-c", _ASK_TOS, LAN_HOST, json.dumps([0x01, 0x00, 0x02]))
    assert json.loads(kernel.ns(kernel.travel, *ask)) == [0, 0, 0]
    assert kernel.count_marked(kernel.far) == 1, "without the rules the mark leaves the bond"
    code = re.sub(r"mod\._refuse_private.*", "mod._mark_first()", _IN_NS)
    for _ in range(2):  # a second `up` changes nothing
        said = kernel.sudo("docker", "exec", kernel.home, "python3", "-c", code, "/zippie_home.py")
        assert "iptables failed" not in said
    assert json.loads(kernel.ns(kernel.travel, *ask)) == [0x01, 0, 0]
    assert kernel.count_marked(kernel.far) == 1, "the mark left the bond"


def test_wireguard_shows_the_mark_outside(kernel):
    kernel.sudo("docker", "exec", kernel.home, "sh", "-c", _WIREGUARD)
    kernel.ip(kernel.home, f"link set wga netns {kernel.travel}")
    kernel.ip(kernel.travel, "addr add 192.0.2.2/24 dev wga", "link set wga up")
    kernel.ns(kernel.travel, "ping", "-c2", "-W2", "192.0.2.1")
    assert kernel.count_marked(kernel.home) == 0
    # EF must not show, or the engine could read the DSCP instead.
    for tos, marked in (("0xb8", 0), ("0xb9", 6)):
        kernel.ns(kernel.travel, "ping", "-c3", "-i0.2", "-W2", "-Q", tos, "192.0.2.1")
        assert kernel.count_marked(kernel.home) == marked, tos
