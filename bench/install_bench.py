"""The shared install, tried on one machine: both ends, old and new, in every order.

A real one-node cluster (kind) runs the home end from its own manifests, so an install
is `kubectl apply` and the way back is `kubectl rollout undo`, as they are live. The
node is a container, and the home pod uses its network, as on the live node.

router  runs the real tunnel and the real Go engine, driven as the agent drives it
relay   forwards between the router and home from one socket each way, as a phone does,
        and also stands for a host on the internet (198.51.100.10, RFC 5737)

Usage: sudo python3 install_bench.py PART NEW_TREE OLD_TREE NEW_ENGINE OLD_ENGINE ROUNDS
PART is install, parts, undo, good or big. BENCH_SUMMARY names the file for the tables.
"""

import json
import os
import re
import shutil
import statistics
import subprocess
import sys
import tempfile
import time
from pathlib import Path

HOME = "deploy/oke/zippie-home"
FAR = "198.51.100.10"
TAG = "zb"
NODE = f"{TAG}-control-plane"
WATCH = Path(__file__).with_name("home-watch.py")
PROBE = f"docker exec {TAG}-router ping -c1 -W2 {FAR}"

RELAY = """
import select, socket, sys
near = socket.socket(socket.AF_INET, socket.SOCK_DGRAM); near.bind(("", 51999))
home = socket.socket(socket.AF_INET, socket.SOCK_DGRAM); home.connect((sys.argv[1], 51902))
peer = None
while True:
    for s in select.select([near, home], [], [])[0]:
        try: data, source = s.recvfrom(65535)
        except OSError: continue
        if s is near:
            peer = source
            try: home.send(data)
            except OSError: pass
        elif peer: near.sendto(data, peer)
"""

# What the agent does once a second, as far as the engine is concerned: ask every leg,
# and take a leg out after six seconds without a frame.
ENGINE = """
import inspect, json, logging, sys, threading, time
from pathlib import Path
sys.path.insert(0, "/agent")
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
from zippie.datapath_port import LinkEndpoint, make_datapath
from zippie.go_datapath import GoDatapath, GoEngine
first = "first_max_kbps" in inspect.signature(GoDatapath.__init__).parameters
legs, reserve = json.loads(sys.argv[1]), json.loads(sys.argv[2])
new = "takeover_after_ms" in GoEngine.__dataclass_fields__
engine = make_datapath("go", ("127.0.0.1", 51830), overtake_max_bytes=250,
    go_engine=GoEngine(socket_path=Path("/run/engine.sock"), binary=Path("/engine"),
                       **({"takeover_after_ms": 500} if new else {})),
    **({"first_max_kbps": 2000} if first else {}))
threading.Thread(target=engine.run, daemon=True).start()
def link(leg):
    return LinkEndpoint(path_id=leg[0], name=leg[1], device=leg[1], remote=(leg[2], leg[3]), weight=100)
for leg in legs:
    while not engine.add_link(link(leg)): time.sleep(0.05)
if reserve and new: engine.set_reserves([link(leg) for leg in reserve])
while True:
    for leg in legs:
        age = engine.link_rx_age_s(leg[0])
        engine.set_link_health(leg[0], age is None or age < 6)
    engine.send_keepalives()
    Path("/run/stats").write_text(json.dumps(engine.stats_dict(), default=str))
    time.sleep(1)
"""


def sh(*args, check=True, timeout=180):
    done = subprocess.run(args, capture_output=True, text=True, timeout=timeout)
    if check and done.returncode:
        raise SystemExit(
            f"{args[:9]} failed\n{done.stdout[-800:]}\n{done.stderr[-1500:]}"
        )
    return done.stdout


def prepared(tree, change=None):
    """The home end's folder as this cluster can take it, broken by `change` if given."""
    files = Path(tempfile.mkdtemp()) / "zippie-home"
    shutil.copytree(Path(tree, HOME), files)
    manifest = files / "zippie-home.yaml"
    text = manifest.read_text()
    # The volume and its class exist on the live cluster only.
    text, volumes = re.subn(r"^  volumeName: .*\n", "", text, flags=re.M)
    text, classes = re.subn(
        r"storageClassName: local-path", "storageClassName: standard", text
    )
    if (volumes, classes) != (1, 1):
        raise SystemExit("the manifest's volume has changed")
    manifest.write_text(text)
    if change:
        change(files)
    return files


def edit(name, *pairs):
    def change(files):
        text = (files / name).read_text()
        for old, new in zip(pairs[::2], pairs[1::2], strict=True):
            if text.count(old) != 1:
                raise SystemExit(f"{name} holds {text.count(old)} times {old!r}")
            text = text.replace(old, new)
        (files / name).write_text(text)

    return change


class Bench:
    def __init__(self, new_tree, old_tree, new_engine, old_engine):
        self.homes = {"new": prepared(new_tree), "old": prepared(old_tree)}
        self.engines = {"new": new_engine, "old": old_engine}
        self.trees = {"new": new_tree, "old": old_tree}
        self.new_tree = new_tree
        self.image = "alpine:3.20"

    def on(self, name, *args, **kw):
        return sh("docker", "exec", f"{TAG}-{name}", *args, **kw)

    def kubectl(self, *args, **kw):
        return sh("kubectl", "-n", "zippie", *args, **kw)

    def container(self, name, *more):
        sh(
            "docker",
            "run",
            "-d",
            "--init",
            "--name",
            f"{TAG}-{name}",
            "--network",
            "kind",
            "--cap-add",
            "NET_ADMIN",
            "--sysctl",
            "net.ipv4.ip_forward=1",
            *more,
            self.image,
            "sleep",
            "7200",
        )

    def address(self, name, network="kind"):
        path = f'{{{{(index .NetworkSettings.Networks "{network}").IPAddress}}}}'
        return sh("docker", "inspect", "-f", path, name).strip()

    def device(self, name, address):
        return re.search(
            rf"^\d+: (\S+)\s+inet {re.escape(address)}/",
            self.on(name, "ip", "-o", "-4", "addr"),
            re.M,
        ).group(1)

    def set_up(self):
        sh("modprobe", "wireguard")
        sh("kind", "create", "cluster", "--name", TAG, "--wait", "120s", timeout=400)
        sh("kubectl", "label", "node", NODE, "zippie.dev/home-exit=true")
        sh("kubectl", "create", "namespace", "zippie")
        # A home that names a missing class is refused after the old one is gone.
        sh("kubectl", "create", "priorityclass", "zippie-home", "--value=90000")
        self.kubectl(
            "create",
            "secret",
            "generic",
            "zippie-home-endpoint",
            "--from-literal=endpoint=home.some-house.net",
        )
        sh("docker", "network", "create", "zc")
        engines = [
            a for v, p in self.engines.items() for a in ("-v", f"{p}:/engine-{v}:ro")
        ]
        agents = [
            a
            for v, t in self.trees.items()
            for a in ("-v", f"{t}/travel/bond-agent/zippie:/agent-{v}/zippie:ro")
        ]
        self.container("router", *engines, *agents)
        self.container("relay")
        for name in ("router", "relay"):
            sh("docker", "network", "connect", "zc", f"{TAG}-{name}")
            self.on(
                name,
                "apk",
                "add",
                "--no-cache",
                "-q",
                "wireguard-tools",
                "python3",
                "iputils",
                "iproute2",
                "iptables",
            )
        self.apply("old")
        self.ready()
        self.pod("zippie-home", "add-client", "car")
        # A client is in the interface from the next start on, as after a live add.
        self.kubectl("delete", "pod", "-l", "app=zippie-home")
        self.ready()
        bundle = json.loads(self.pod("cat", "/var/lib/zippie/clients/car.client.json"))
        self.server = json.loads(self.pod("cat", "/var/lib/zippie/server.json"))[
            "server_address"
        ].split("/")[0]
        path = bundle["client"]["paths"][0]
        self.on(
            "router",
            "sh",
            "-c",
            f"""set -e
            echo '{path["private_key"]}' > /run/key
            ip link add pbz0 type wireguard
            wg set pbz0 private-key /run/key peer {bundle["home"]["server_public_key"]} \\
              allowed-ips 0.0.0.0/0 endpoint 127.0.0.1:51830 persistent-keepalive 25
            ip addr add {path["address_cidr"]} dev pbz0
            ip link set pbz0 mtu 1380 up
            ip route add {self.server}/32 dev pbz0
            ip route add {FAR}/32 dev pbz0""",
        )
        node, relay = self.address(NODE), f"{TAG}-relay"
        self.on("relay", "ip", "addr", "add", f"{FAR}/32", "dev", "lo")
        sh(
            "docker",
            "exec",
            NODE,
            "ip",
            "route",
            "add",
            f"{FAR}/32",
            "via",
            self.address(relay),
        )
        sh("docker", "exec", "-d", relay, "python3", "-c", RELAY, node)
        router = f"{TAG}-router"
        self.direct = [1, self.device("router", self.address(router)), node, 51902]
        self.phone = [
            2,
            self.device("router", self.address(router, "zc")),
            self.address(relay, "zc"),
            51999,
        ]
        self.start_router("old", [self.direct, self.phone])
        sh(
            "docker",
            "exec",
            "-d",
            router,
            "sh",
            "-c",
            f"ping -D -i 0.05 {FAR} > /run/pings 2>&1",
        )
        self.settle(time.time())

    def pod(self, *args):
        return self.kubectl("exec", "deploy/zippie-home", "--", *args)

    def ready(self):
        wait = ("rollout", "status", "deploy/zippie-home", "--timeout=180s")
        if "successfully rolled out" not in self.kubectl(
            *wait, check=False, timeout=200
        ):
            print(self.kubectl("get", "pods,pvc", "-o", "wide", check=False))
            print(
                self.kubectl("describe", "pod", "-l", "app=zippie-home", check=False)[
                    -2500:
                ]
            )
            print(
                self.kubectl("logs", "deploy/zippie-home", "--tail=60", check=False)[
                    -3000:
                ]
            )
            raise SystemExit("the home pod is not ready")

    def apply(self, version):
        files = self.homes.get(version, version)
        sh("kubectl", "apply", "-k", str(files), "--server-side", "--force-conflicts")

    def revision(self):
        sets = json.loads(
            self.kubectl("get", "rs", "-l", "app=zippie-home", "-o", "json")
        )["items"]
        return next(
            s["metadata"]["annotations"]["deployment.kubernetes.io/revision"]
            for s in sets
            if s["spec"]["replicas"]
        )

    def home(self, how):
        """new or old: an install. restart: the same version. back: the kept revision."""
        since = time.time()
        if how == "restart":
            self.kubectl("delete", "pod", "-l", "app=zippie-home", "--wait=false")
        elif how == "back":
            self.kubectl(
                "rollout", "undo", "deploy/zippie-home", f"--to-revision={self.kept}"
            )
        else:
            self.kept = self.revision()
            self.apply(how)
        pause = self.settle(since)
        self.ready()
        return pause

    def start_router(self, version, legs, reserve=()):
        self.on(
            "router",
            "sh",
            "-c",
            f"rm -f /run/stats; ln -sfn /agent-{version} /agent; "
            f"ln -sfn /engine-{version} /engine",
        )
        sh(
            "docker",
            "exec",
            "-d",
            f"{TAG}-router",
            "sh",
            "-c",
            'exec python3 -B -c "$0" "$1" "$2" > /run/engine.log 2>&1',
            ENGINE,
            json.dumps(legs),
            json.dumps(list(reserve)),
        )

    def router(self, version, legs=None, reserve=()):
        since = time.time()
        # The engine stops when its parent's pipe closes, as on the router.
        self.on(
            "router",
            "sh",
            "-c",
            "pkill -f [d]atapath_port; for i in 1 2 3 4 5 6 7 8 9 10; do "
            "pgrep -x engine >/dev/null || exit 0; sleep 0.2; done; ps; exit 1",
        )
        self.start_router(version, legs or [self.direct, self.phone], reserve)
        return self.settle(since)

    def answers(self):
        text = self.on("router", "cat", "/run/pings")
        return [
            (float(t), int(n))
            for t, n in re.findall(
                r"^\[(\d+\.\d+)\] \d+ bytes from .*icmp_seq=(\d+)", text, re.M
            )
        ]

    def settle(self, since, need=2.0, within=120):
        """The longest pause since then, once answers have come steadily for two seconds."""
        deadline = time.time() + within
        while time.time() < deadline:
            times = [since] + [t for t, _ in self.answers() if t > since]
            steady = sum(t > times[-1] - need for t in times) >= 36
            # The ping writes in blocks, so the newest line can be some seconds old. A
            # change can take a while to begin, so the first seconds are not the end.
            if times[-1] - since > 12 and steady and time.time() - times[-1] < 5:
                return max(b - a for a, b in zip(times, times[1:], strict=False))
            time.sleep(0.5)
        print(self.kubectl("get", "pods", "-o", "wide", check=False))
        print(
            self.kubectl("logs", "deploy/zippie-home", "--tail=30", check=False)[-1800:]
        )
        rules = (
            "iptables-save -t nat | grep -E '5190|5193'; wg show pb-home0 | grep -v key"
        )
        print(
            self.kubectl(
                "exec", "deploy/zippie-home", "--", "sh", "-c", rules, check=False
            )
        )
        look = (
            "cat /run/engine.log; ps | cut -c1-150; tail -3 /run/pings; cat /run/stats; echo;"
            "wg show pbz0 | grep -v key; ip -o -4 addr; ip route"
        )
        print(self.on("router", "sh", "-c", look, check=False))
        raise SystemExit(f"no steady answers within {within} s")

    def lost(self, since, until):
        """Pings sent in that time without an answer, by the numbers of the answered ones."""
        got = [n for t, n in self.answers() if since <= t <= until]
        return 100 * (1 - len(set(got)) / (got[-1] - got[0] + 1)) if got else 100.0

    def block(self, leg, kind, on):
        """silent: the packets of this leg are lost on the way, in both directions.
        gone: the router cannot send on it at all, as when an uplink disappears."""
        act = "-I" if on else "-D"
        drop = ("-p", "udp", "-j", "DROP")
        rules = [("INPUT", "-i", leg[1], *drop)]
        if kind == "gone":
            rules.append(("OUTPUT", "-o", leg[1], *drop))
        if kind == "down first":
            # The answers stop first and the way out a moment later.
            rules.append(("OUTPUT", "-o", leg[1], *drop))
        pause = "; sleep 0.3; " if kind == "down first" and on else "; "
        script = pause.join("iptables " + " ".join((act, *rule)) for rule in rules)
        far = f"{TAG}-relay" if leg is self.phone else NODE
        own = self.address(f"{TAG}-router", "zc" if leg is self.phone else "kind")
        if kind == "silent":
            sh(
                "docker",
                "exec",
                far,
                "iptables",
                "-t",
                "raw",
                act,
                "PREROUTING",
                "-s",
                own,
                *drop,
            )
        self.on("router", "sh", "-c", script)

    def count(self, name):
        return json.loads(self.on("router", "cat", "/run/stats"))["transport"].get(
            name, 0
        )

    def kernel_state(self):
        text = self.pod(
            "sh",
            "-c",
            """set -e
            for t in nat mangle filter; do iptables-save -t $t; done | sed 's/\\[[0-9]*:[0-9]*\\]//' | grep -E 'zippie|ZIPPIE|pb-home0|519|eth0 -j MASQ'
            wg show pb-home0 public-key; wg show pb-home0 listen-port; wg show pb-home0 allowed-ips
            sha256sum /etc/wireguard/pb-home0.conf /var/lib/zippie/server.json""",
        )
        return sorted(
            re.sub(r"\[\d+:\d+\]", "", ln) for ln in text.splitlines() if ln[:1] != "#"
        )

    def close(self):
        for name in ("router", "relay", "client"):
            sh("docker", "rm", "-f", f"{TAG}-{name}", check=False)
        sh("kind", "delete", "cluster", "--name", TAG, check=False)
        sh("docker", "network", "rm", "zc", check=False)


def difference(before, after):
    left = [ln for ln in after if ln not in before]
    gone = [ln for ln in before if ln not in after]
    if gone or left:
        raise SystemExit(
            f"the way back does not restore the state: gone {gone}, left {left}"
        )
    return "nothing is missing and nothing is left behind"


def install_and_back(bench, rounds, say):
    steps = [
        ("home old, restarted", "home", "restart"),
        ("INSTALL home, router old", "home", "new"),
        ("INSTALL router, home new", "router", "new"),
        ("home new, restarted", "home", "restart"),
        ("WAY BACK home, router new", "home", "back"),
        ("INSTALL home again, router new", "home", "new"),
        ("WAY BACK router, home new", "router", "old"),
        ("WAY BACK home, router old", "home", "back"),
    ]
    before = bench.kernel_state()
    seconds = {step[0]: [] for step in steps}
    for _ in range(rounds):
        for name, end, how in steps:
            seconds[name].append(getattr(bench, end)(how))
            print(name, seconds[name][-1], flush=True)
            time.sleep(2)
    say("| Step | Longest pause, each round (s) |\n|---|---|")
    for name, values in seconds.items():
        say(f"| {name} | {', '.join(f'{v:.1f}' for v in values)} |")
    say(
        f"\nHome's rules, keys and files after the last way back, {difference(before, bench.kernel_state())}"
    )


# One home end broken on purpose for each line of the kit's table.
PACKETS = "zippie-pkg/home_transport.py"
BROKEN = {
    "the new pod is not ready": edit(
        PACKETS,
        "    t = build_home_transport(cfg)\n    stop",
        "    time.sleep(9999)\n    t = build_home_transport(cfg)\n    stop",
    ),
    "a container has restarted": edit(
        "zippie-home.yaml",
        "              trap 'exit 0' TERM INT\n",
        "              sleep 8; exit 1\n",
    ),
    "the packet process has ended": edit(
        PACKETS,
        "    t = build_home_transport(cfg)\n    stop",
        "    raise SystemExit(1)\n    t = build_home_transport(cfg)\n    stop",
    ),
    "home writes no count of packets": edit(
        PACKETS, "STATS_INTERVAL_S = 60.0", "STATS_INTERVAL_S = 1e9"
    ),
    "no new packet comes from the router": edit(
        "zippie-pkg/transport.py",
        "        frame = self._verify_mac(raw)\n",
        "        return []\n        frame = self._verify_mac(raw)\n",
    ),
    "home dies after a minute and a half": edit(
        "zippie-pkg/transport.py",
        "        frame = self._verify_mac(raw)\n",
        "        if time.monotonic() - _BORN > 90:\n            return []\n"
        "        frame = self._verify_mac(raw)\n",
        "log = logging.getLogger(",
        "_BORN = time.monotonic()\nlog = logging.getLogger(",
    ),
}


def undo(bench, rounds, say):
    before = bench.kernel_state()
    say(
        "| Broken on purpose | The watch said | Start to way back (s) | Way back to packets (s) | Without packets in all (s) |\n|---|---|---|---|---|"
    )
    for name, change in BROKEN.items():
        print(sh(sys.executable, str(WATCH), "before", "--probe", PROBE), flush=True)
        good = bench.revision()
        since = time.time()
        bench.apply(prepared(bench.new_tree, change))
        done = subprocess.run(
            [sys.executable, str(WATCH), "watch", "--undo", "--probe", PROBE],
            capture_output=True,
            text=True,
            timeout=900,
        )
        decided = time.time()
        print(done.stdout, done.stderr, flush=True)
        if done.returncode != 1 or "WENT BACK" not in done.stdout:
            raise SystemExit(f"{name}: the watch did not go back")
        bench.settle(decided)
        bench.ready()
        times = [since] + [t for t, _ in bench.answers() if t > since]
        silent = sum(b - a for a, b in zip(times, times[1:], strict=False) if b - a > 1)
        back = next(
            t for t in times if t > decided and sum(t <= u < t + 2 for u in times) >= 36
        )
        said = re.search(r"BAD: (.*)", done.stdout)[1]
        say(
            f"| {name} | {said} | {decided - since:.0f} | {back - decided:.1f} | {silent:.0f} |"
        )
        if bench.revision() == good:
            raise SystemExit("rollout undo makes a new revision, so this is not one")
        difference(before, bench.kernel_state())
    say("\nAfter each way back home's rules, keys and files were as before.")


def good(bench, rounds, say):
    print(sh(sys.executable, str(WATCH), "before", "--probe", PROBE), flush=True)
    bench.home("new")
    done = subprocess.run(
        [sys.executable, str(WATCH), "watch", "--undo", "--probe", PROBE],
        capture_output=True,
        text=True,
        timeout=1200,
    )
    print(done.stdout, done.stderr, flush=True)
    say(
        f"\n**A good new home end under the watch:** {done.stdout.strip().splitlines()[-1]}"
    )
    if done.returncode:
        raise SystemExit("the watch did not accept a good version")


def pauses(bench, since, until=None):
    until = until or time.time()
    times = [since] + [t for t, _ in bench.answers() if since < t < until] + [until]
    return max(b - a for a, b in zip(times, times[1:], strict=False))


def cut(bench, rounds, leg, kind, hold=8):
    """The longest pause while a leg is away, and in the seconds after it is back."""
    away, back = [], []
    for _ in range(rounds):
        since = time.time()
        bench.block(leg, kind, True)
        time.sleep(hold)
        middle = time.time()
        bench.block(leg, kind, False)
        time.sleep(6)
        end = time.time()
        time.sleep(3)  # the ping writes in blocks
        away.append(pauses(bench, since, middle))
        back.append(pauses(bench, middle, end))
    return away, back


def new_parts(bench, rounds, say):
    said = lambda values: ", ".join(f"{v:.2f}" for v in values)  # noqa: E731
    slow = []
    bench.home("new")
    say(
        "| What fails | Legs | Longest pause while it is away (s) | After it is back (s) | Takeovers |\n|---|---|---|---|---|"
    )
    bench.router("new", [bench.direct], [bench.phone])
    time.sleep(4)
    for kind in ("silent", "gone", "down first"):
        count = bench.count("takeovers")
        away, back = cut(bench, rounds, bench.direct, kind)
        say(
            f"| the only leg, {kind} | relay in reserve | {said(away)} | {said(back)} | "
            f"{bench.count('takeovers') - count} |"
        )
        slow += away
    print(bench.on("router", "grep", "-i", "takeover", "/run/engine.log", check=False))
    bench.router("new")
    time.sleep(4)
    for kind in ("silent", "gone", "down first"):
        for name, leg in (
            ("the direct leg", bench.direct),
            ("the relay's leg", bench.phone),
        ):
            away, back = cut(bench, rounds, leg, kind)
            say(f"| {name}, {kind} | both carry | {said(away)} | {said(back)} | |")
    first = bench.count("sent_first")
    bench.on("router", "ping", "-q", "-c", "100", "-i", "0.05", "-Q", "1", FAR)
    time.sleep(1.5)
    router_first = bench.count("sent_first") - first
    chain = bench.pod(
        "iptables",
        "-t",
        "mangle",
        "-nvxL",
        "ZIPPIE-FIRST",
    )
    counted = [int(ln.split()[0]) for ln in chain.splitlines()[2:]]
    time.sleep(61)
    logs = bench.kubectl("logs", "deploy/zippie-home")
    home_first = re.findall(r"'sent_first': (\d+)", logs)
    say(
        f"\n**100 marked packets each way through the real tunnel:** the router sent {router_first} "
        f"first, home's three rules matched {counted}, home sent {home_first[-1] if home_first else '?'} first"
    )
    if (
        router_first < 95
        or min(counted) < 95
        or not home_first
        or int(home_first[-1]) < 95
    ):
        raise SystemExit("the mark does not come through the tunnel")
    if statistics.median(slow) >= 2:
        raise SystemExit("the takeover is slower than two seconds")


# UDP that must not be split, both ways through the router and home. IP_MTU_DISCOVER 3
# sets the mark and ignores what routers answer, as a phone's own tunnel does.
BIG_SERVER = """
import socket, time
s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
s.bind(("198.51.100.10", 7000)); s.setsockopt(0, 10, 3)
while True:
    data, who = s.recvfrom(2048)
    if data[:4] == b"down":  # send 20 big ones back
        size = int(data[4:])
        for i in range(20): s.sendto(bytes(size), who); time.sleep(0.02)
    elif data[:4] == b"seen": s.sendto(str(seen).encode(), who); seen = 0
    elif data[:4] == b"zero": seen = 0
    else: seen += 1
"""
BIG_CLIENT = """
import socket, sys, time
size = int(sys.argv[1]) - 28
s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM); s.setsockopt(0, 10, 3); s.settimeout(2)
to = ("198.51.100.10", 7000)
s.sendto(b"zero", to); time.sleep(0.2)
for i in range(20): s.sendto(bytes(size), to); time.sleep(0.02)
time.sleep(0.5); s.sendto(b"seen", to); up = int(s.recv(2048))
s.sendto(b"down" + str(size).encode(), to); down = 0
try:
    while True: s.recv(2048); down += 1
except socket.timeout: pass
print(up, down)
"""


def big(bench, rounds, say):
    """Packets that may not be split, from a client behind the router, by the node's MTU."""
    bench.home("new")
    bench.router("new")
    bench.on(
        "router", "ip", "link", "set", "pbz0", "mtu", "1263"
    )  # as on the live router
    bench.container("client")
    for name in ("client", "router"):
        bench.on(
            name,
            "apk",
            "add",
            "--no-cache",
            "-q",
            "python3",
            "iproute2",
            "iptables",
            "nftables",
        )
    router = bench.address(f"{TAG}-router")
    bench.on("client", "ip", "route", "add", f"{FAR}/32", "via", router)
    bench.on(
        "router",
        "iptables",
        "-t",
        "nat",
        "-A",
        "POSTROUTING",
        "-o",
        "pbz0",
        "-j",
        "MASQUERADE",
    )
    sh("docker", "exec", "-d", f"{TAG}-relay", "python3", "-c", BIG_SERVER)
    unmark = (
        "add table ip zsplit; add chain ip zsplit f { type filter hook forward priority -150; };"
        "add rule ip zsplit f oifname pbz0 ip protocol udp ip length > 1263 ip frag-off set 0"
    )
    say(
        "| Node's link | Tunnel at home | Packet | Rule on the router | Up, of 20 | Down, of 20 |\n|---|---|---|---|---|---|"
    )
    for link in (1500, 1400):
        sh("docker", "exec", NODE, "ip", "link", "set", "eth0", "mtu", str(link))
        # wg-quick takes its size from the link when it creates the interface.
        sh("docker", "exec", NODE, "ip", "link", "del", "pb-home0", check=False)
        bench.home("restart")
        at_home = bench.pod("cat", "/sys/class/net/pb-home0/mtu").strip()
        for rule in (False, True):
            if rule:
                bench.on("router", "nft", unmark)
            for size in (1200, 1263, 1300, 1340):
                up, down = bench.on(
                    "client", "python3", "-c", BIG_CLIENT, str(size)
                ).split()
                say(
                    f"| {link} | {at_home} | {size} | {'on' if rule else 'off'} | {up} | {down} |"
                )
            if rule:
                bench.on("router", "nft", "delete table ip zsplit")
    print(bench.pod("grep", "^Ip:", "/proc/net/snmp"))


def main():
    part, rounds = sys.argv[1], int(sys.argv[6])
    out = open(os.environ["BENCH_SUMMARY"], "a")

    def say(text):
        print(text, flush=True)
        out.write(text + "\n")
        out.flush()

    bench = Bench(*sys.argv[2:6])
    try:
        bench.set_up()
        if part == "install":
            install_and_back(bench, rounds, say)
        elif part == "parts":
            new_parts(bench, rounds, say)
        elif part == "big":
            big(bench, rounds, say)
        elif part == "undo":
            undo(bench, rounds, say)
        else:
            good(bench, rounds, say)
    finally:
        bench.close()


if __name__ == "__main__":
    main()
