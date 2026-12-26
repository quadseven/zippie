"""The home pod is replaced, and put back, while packets cross a real tunnel (#819).

Runs the pod's own script in the deployed image, a real kernel tunnel and the real Go
engine. Two containers stand in for the machines: `node` lends its network to every
home pod, as the cluster node does, and `router` runs the engine. A ping crosses the
tunnel ten times a second, and its longest pause is the gap.

It leaves out what the cluster adds before a container starts and the checks the
router's agent makes, so a real gap is longer than the one printed here.

It needs passwordless sudo and docker, which the hosted Linux runner has.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import textwrap
import time
import warnings
from pathlib import Path

import pytest

from go_engine import go_binary  # noqa: F401

REPO = Path(__file__).resolve().parents[3]
HOME = Path("deploy/oke/zippie-home")
# The home end that was live before #802, for the trial of the way back.
BEFORE = "84a422618f592e23d40f05aedb84fb039c33e53b"
# Neither may take longer than this, or the bench itself is broken.
BACK_WITHIN_S = 40

_ENGINE = """
import sys, threading, time
from pathlib import Path
sys.path.insert(0, "/agent")
from zippie.datapath_port import LinkEndpoint, make_datapath
from zippie.go_datapath import GoEngine
engine = make_datapath("go", ("127.0.0.1", 51830), overtake_max_bytes=250,
    go_engine=GoEngine(socket_path=Path("/tmp/engine.sock"), binary=Path("/engine")))
threading.Thread(target=engine.run, daemon=True).start()
leg = LinkEndpoint(path_id=1, name="wan", device="eth0", remote=(sys.argv[1], 51902), weight=100)
while not engine.add_link(leg): time.sleep(0.1)
while True:
    engine.send_keepalives(); time.sleep(1)
"""


def _sudo(*args: str, check: bool = True) -> str:
    done = subprocess.run(["sudo", "-n", *args], capture_output=True, text=True, timeout=180)
    assert not check or done.returncode == 0, (args[:9], done.stdout[-600:], done.stderr[-1500:])
    return done.stdout


def _can_run() -> bool:
    if not sys.platform.startswith("linux") or not shutil.which("docker"):
        return False
    if not shutil.which("sudo"):
        return False
    return subprocess.run(["sudo", "-n", "true"], capture_output=True).returncode == 0


class _Version:
    """One version of the home end: its files, and the script its pod runs."""

    def __init__(self, tree: Path) -> None:
        self.files = tree / HOME
        self.manifest = (self.files / "zippie-home.yaml").read_text(encoding="utf-8")
        self.config = (self.files / "zippie-home-config.yaml").read_text(encoding="utf-8")

    def script(self) -> str:
        start = self.manifest.index("            - |\n") + len("            - |\n")
        return textwrap.dedent(
            self.manifest[start : self.manifest.index("\n          env:\n", start)]
        )

    def setting(self, key: str) -> str:
        found = re.findall(rf'^  {key}: "(.*)"$', self.config, re.MULTILINE)
        assert len(found) == 1, key
        return found[0]


class _Bench:
    def __init__(self, tmp_path: Path, engine: Path) -> None:
        tag = f"zb{os.getpid()}"
        self.node, self.router, self.pod = f"{tag}n", f"{tag}r", f"{tag}p"
        self.state = tmp_path / "state"
        (self.state / "wireguard").mkdir(parents=True)
        self.engine = engine
        self.image = ""

    def run(self, name: str, *args: str) -> str:
        return _sudo("docker", "exec", name, *args)

    def _home(self, version: _Version, script: str, *how: str) -> str:
        env = {
            "PYTHONUNBUFFERED": "1",
            "ZIPPIE_HOME_ENDPOINT": "home.some-house.net",
            "ZIPPIE_HOME_PORTS": version.setting("ports"),
            "ZIPPIE_HOME_WAN": version.setting("wan_iface"),
            "ZIPPIE_HOME_STATE": "/var/lib/zippie",
            "ZIPPIE_TRANSPORT_PORT": version.setting("transport_port"),
            "ZIPPIE_TRANSPORT_PUBLIC_PORTS": version.setting("transport_public_ports"),
        }
        mounts = {
            version.files / "zippie_home.py": "/scripts/zippie_home.py:ro",
            version.files / "zippie-pkg": "/pkg/zippie:ro",
            self.state: "/var/lib/zippie",
            self.state / "wireguard": "/etc/wireguard",
        }
        return _sudo(
            *("docker", "run", *how, "--network", f"container:{self.node}"),
            *("--cap-add", "NET_ADMIN", "--cap-add", "NET_RAW"),
            *(arg for key, value in env.items() for arg in ("-e", f"{key}={value}")),
            *(arg for src, dst in mounts.items() for arg in ("-v", f"{src}:{dst}")),
            *(self.image, "/bin/sh", "-c", script),
        )

    def start(self, version: _Version) -> None:
        self._home(version, version.script(), "-d", "--name", self.pod)

    def stop(self) -> None:
        # The cluster's own order for this Deployment: a signal, 30 s of grace, then
        # the old pod is gone before the new one is created.
        _sudo("docker", "stop", "-t", "30", self.pod)
        _sudo("docker", "rm", "-f", self.pod)

    def set_up(self, first: _Version) -> None:
        self.image = re.findall(r"^\s+image: (alpine:\S+)$", first.manifest, re.MULTILINE)[0]
        _sudo("modprobe", "wireguard")
        for name in (self.node, self.router):
            mounts = []
            if name == self.router:
                agent = REPO / "travel/bond-agent/zippie"
                mounts = ["-v", f"{agent}:/agent/zippie:ro", "-v", f"{self.engine}:/engine:ro"]
            _sudo(
                *("docker", "run", "-d", "--name", name, "--cap-add", "NET_ADMIN", *mounts),
                *("--sysctl", "net.ipv4.ip_forward=1", self.image, "sleep", "1800"),
            )
        self.run(
            self.router, *"apk add --no-cache wireguard-tools python3 iputils iproute2".split()
        )
        # A client has to be known before the first start, as it is on a live home end.
        prepare = first.script().split("zippie-home up")[0] + "zippie-home add-client car\n"
        self._home(first, prepare, "--rm")
        bundle = json.loads(_sudo("cat", str(self.state / "clients/car.client.json")))
        server = json.loads(_sudo("cat", str(self.state / "server.json")))
        self.server = server["server_address"].split("/")[0]
        path = bundle["client"]["paths"][0]
        tunnel = f"""set -e
            echo '{path["private_key"]}' > /tmp/key
            ip link add pbz0 type wireguard
            wg set pbz0 private-key /tmp/key peer {bundle["home"]["server_public_key"]} \\
              allowed-ips 0.0.0.0/0 endpoint 127.0.0.1:51830 persistent-keepalive 25
            ip addr add {path["address_cidr"]} dev pbz0
            ip link set pbz0 mtu 1400 up
            ip route add {self.server}/32 dev pbz0"""
        self.run(self.router, "sh", "-c", tunnel)
        address = _sudo(
            *(
                "docker",
                "inspect",
                "-f",
                "{{range .NetworkSettings.Networks}}{{.IPAddress}}{{end}}",
                self.node,
            )
        ).strip()
        self.start(first)
        _sudo("docker", "exec", "-d", self.router, "python3", "-c", _ENGINE, address)
        ping = f"ping -D -i 0.1 {self.server} > /tmp/pings 2>&1"
        _sudo("docker", "exec", "-d", self.router, "sh", "-c", ping)

    def answers(self) -> list[float]:
        """When each ping was answered."""
        text = self.run(self.router, "cat", "/tmp/pings")
        return [float(t) for t in re.findall(r"^\[(\d+\.\d+)\] \d+ bytes from", text, re.MULTILINE)]

    def wait_for_answers(self, since: float) -> float:
        """The longest pause since then, once pings have been answered for two seconds."""
        deadline = time.time() + BACK_WITHIN_S
        while time.time() < deadline:
            times = [since, *(t for t in self.answers() if t > since)]
            steady = [t for t in times if t > times[-1] - 2]
            if len(times) > 20 and len(steady) >= 18 and times[-1] - since > 3:
                return max(b - a for a, b in zip(times, times[1:]))  # noqa: B905
            time.sleep(0.5)
        logs = subprocess.run(
            ["sudo", "-n", "docker", "logs", "--tail", "40", self.pod],
            capture_output=True,
            text=True,
        )
        pytest.fail(f"no answers after {BACK_WITHIN_S} s\n{logs.stdout}\n{logs.stderr}")

    def replace(self, version: _Version) -> float:
        since = time.time()
        self.stop()
        self.start(version)
        return self.wait_for_answers(since)

    def rules_and_tunnel(self) -> list[str]:
        """Everything the home end keeps in the node's kernel and on its volume."""
        script = """set -e
            for t in nat mangle filter; do iptables-save -t $t; done
            wg show pb-home0 public-key; wg show pb-home0 listen-port
            wg show pb-home0 allowed-ips; ip -o addr show dev pb-home0
            sha256sum /etc/wireguard/pb-home0.conf /var/lib/zippie/server.json"""
        lines = self.run(self.pod, "sh", "-c", script).splitlines()
        # Not the counters, and not the number the kernel gave the interface.
        lines = [re.sub(r"\[\d+:\d+\]|^\d+: ", "", ln) for ln in lines if ln[:1] != "#"]
        assert any("ZIPPIE-PRIVATE" in ln for ln in lines) and any("REDIRECT" in ln for ln in lines)
        return sorted(lines)

    def close(self) -> None:
        for name in (self.pod, self.router, self.node):
            _sudo("docker", "rm", "-f", name, check=False)
        # The pods wrote their state as root.
        _sudo("rm", "-rf", str(self.state), check=False)


@pytest.fixture()
def bench(tmp_path, go_binary):  # noqa: F811
    if not _can_run():
        if os.environ.get("GITHUB_ACTIONS") and sys.platform.startswith("linux"):
            pytest.fail("the hosted runner must run this bench")
        pytest.skip("needs passwordless sudo and docker")
    made = _Bench(tmp_path, go_binary)
    try:
        yield made
    finally:
        made.close()


@pytest.fixture()
def before(tmp_path):
    """The home end from before #802, out of git."""
    git = ["git", "-C", str(REPO)]
    subprocess.run([*git, "fetch", "-q", "--depth=1", "origin", BEFORE], check=True, timeout=60)
    tree = tmp_path / "before"
    tree.mkdir()
    archive = subprocess.run([*git, "archive", BEFORE, str(HOME)], check=True, capture_output=True)
    subprocess.run(["tar", "-x", "-C", str(tree)], input=archive.stdout, check=True)
    return _Version(tree)


def test_the_way_back_to_the_home_end_before_this_one(bench, before, tmp_path):
    now = _Version(REPO)
    broken_tree = tmp_path / "broken"
    shutil.copytree(REPO / HOME, broken_tree / HOME)
    transport = broken_tree / HOME / "zippie-pkg/home_transport.py"
    transport.write_text('raise SystemExit("a version that cannot start")\n', encoding="utf-8")
    broken = _Version(broken_tree)

    bench.set_up(before)
    bench.wait_for_answers(time.time())
    state = bench.rules_and_tunnel()

    gaps = {"the version before, restarted": bench.replace(before)}
    gaps["install"] = bench.replace(now)
    assert bench.rules_and_tunnel() == state
    gaps["this version, restarted"] = bench.replace(now)
    assert bench.rules_and_tunnel() == state
    gaps["way back"] = bench.replace(before)
    assert bench.rules_and_tunnel() == state

    bench.stop()
    bench.start(broken)
    time.sleep(8)
    down_since = time.time()
    assert not [t for t in bench.answers() if t > down_since - 4], "the broken one carried"
    gaps["way back from a version that cannot start"] = bench.replace(before)
    assert bench.rules_and_tunnel() == state

    warnings.warn(
        "home pod gaps in seconds: " + ", ".join(f"{k} {v:.1f}" for k, v in gaps.items()),
        stacklevel=1,
    )
    # This version leaves the tunnel up, so its own restart cannot be the slower one.
    assert gaps["this version, restarted"] <= gaps["the version before, restarted"] + 1
