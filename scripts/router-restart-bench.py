#!/usr/bin/env python3
"""How long an install on the router cuts a device behind it, measured with the real agent.

Four containers on one machine: a device, the router, the home end and a host on the
internet that is also the uplink's gateway. The router runs the real agent, the real Go
engine and the real tunnel, and is stopped and started by its own service file and its own
`restart-once.sh`. The way back is its own `deploy-rollback.sh`.

The device asks the host ten times a second, each time over a new connection, and once
more over one connection that stays open. The host answers with the address it sees, so
each answer says whether the bond or the plain uplink carried it.

It cannot show radios, a phone leg, or what a vendor's firmware adds to the firewall.

Usage: sudo python3 router-restart-bench.py OLD_TREE NEW_TREE ENGINE LOAD_SECONDS ROUNDS [PART]
PART is `rounds`, the installs somebody starts, or one that nobody watches: `good`; `dies`,
an agent that ends at once; `unloadable`, a package that cannot be loaded; `deaf`, a bond
that has the route and carries nothing; `late`, the same after the router found the install
good. The `power-` parts pull the router's plug: `power-good` and `power-dies` a minute after
the restart, `power-copy` when half of the package is there. Without PART all are played.
LOAD_SECONDS is how long the agent takes to load on the real router; the router container
gets so little processor time that it takes as long. BENCH_SUMMARY names a file for the table.
"""

import json
import os
import re
import subprocess
import sys
import tempfile
import time
from pathlib import Path

FAR = "198.51.100.10"
# The networks are RFC 5737 documentation ranges.
WAN = {"far": "203.0.113.2", "home": "203.0.113.3", "router": "203.0.113.4"}
# The hosts that the router's own scripts ask: install-watch.sh and watchdog.sh.
ASKED = "1.1.1.1 9.9.9.9 45.90.28.0 45.90.30.0"
LAN = {"router": "192.0.2.4", "device": "192.0.2.5"}
# The router runs Python 3.9, which this older image has.
IMAGES = {"router": "alpine:3.15"}
IMAGE = "zippie-restart-bench"
LIVE = "/opt/zippie-agent/zippie"

HOST = """
import socket, sys, threading
def lines(c):
    try:
        while data := c.recv(4096): c.sendall(data)
    except OSError: pass
def tcp():
    s = socket.create_server(("", 7000))
    while True: threading.Thread(target=lines, args=(s.accept()[0],), daemon=True).start()
threading.Thread(target=tcp, daemon=True).start()
u = socket.socket(socket.AF_INET, socket.SOCK_DGRAM); u.bind((sys.argv[1], 7000))  # its answers must come from there
while True:
    data, who = u.recvfrom(100); u.sendto(data + b" " + who[0].encode(), who)
"""

DEVICE = """
import selectors, socket, sys, time
far = (sys.argv[1], 7000)
sel, out, sent = selectors.DefaultSelector(), open("/run/answers", "a", buffering=1), {}
kept, n, due = None, 0, time.time()
def keep():
    global kept
    try:
        kept = socket.create_connection(far, 2); kept.setblocking(False)
        sel.register(kept, selectors.EVENT_READ, "kept")
    except OSError: kept = None
keep()
def lose():
    global kept
    sel.unregister(kept); kept.close(); kept = None
    out.write(f"lost {time.time():.3f}\\n")
while True:
    now = time.time()
    if now >= due:
        due += 0.1; n += 1
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM); s.setblocking(False)
        sel.register(s, selectors.EVENT_READ, now); sent[s] = now
        try: s.sendto(str(n).encode(), far)
        except OSError: pass
        if kept:
            try: kept.send(b"x")
            except BlockingIOError: pass
            except OSError: lose()
        for s, at in list(sent.items()):
            if now - at > 3: sel.unregister(s); s.close(); del sent[s]
    for key, _ in sel.select(max(0, due - time.time())):
        try: data = key.fileobj.recv(4096)
        except OSError: data = b""
        if key.data == "kept":
            if data: out.write(f"open {time.time():.3f}\\n")
            else: lose()
        elif data:
            out.write(f"new {key.data:.3f} {data.decode().split()[1]}\\n")
            sel.unregister(key.fileobj); del sent[key.fileobj]; key.fileobj.close()
"""

# The parts of OpenWrt that the router's own scripts call.
OPENWRT = r"""
set -e
mkdir -p /etc/init.d /etc/zippie/state /run/zippie /opt/zippie-agent /var/lock
# These are links to busybox, and a write would go through them.
rm -f /usr/bin/logger
cat > /etc/rc.common <<'E'
#!/bin/sh
procd_open_instance() { :; }
procd_close_instance() { :; }
procd_set_param() { [ "$1" = command ] && { shift; setsid /usr/bin/supervise "$@" </dev/null >/dev/null 2>&1 & }; return 0; }
script=$1; act=$2; . "$script"
case $act in
  disable) : > /run/disabled ;;
  enable) rm -f /run/disabled ;;
  start) start_service ;;
  stop) stop_service
    # procd: ask, wait five seconds, then end it.
    [ -s /run/agent.pid ] || exit 0
    kill $(cat /run/supervise.pid) 2>/dev/null || :; p=$(cat /run/agent.pid); kill $p 2>/dev/null || :
    for i in $(seq 50); do [ -e /proc/$p ] || break; sleep 0.1; done; kill -9 $p 2>/dev/null || :; rm -f /run/agent.pid ;;
esac
E
cat > /usr/bin/supervise <<'E'
#!/bin/sh
echo $$ > /run/supervise.pid
while :; do "$@" >> /run/agent.log 2>&1 & p=$!; echo $p > /run/agent.pid; wait $p; sleep 5; done
E
printf '#!/bin/sh\nshift; shift; [ $# -gt 0 ] || set -- "$(cat)"; echo "$(date +%%T) $*" >> /run/log\n' > /usr/bin/logger
printf '#!/bin/sh\nexit 0\n' > /etc/init.d/cron
printf '#!/bin/sh\nexec busybox ps -o pid,args\n' > /usr/local/bin/ps
chmod +x /etc/rc.common /usr/bin/supervise /usr/bin/logger /etc/init.d/cron /usr/local/bin/ps
cp /old/travel/gl-mt3000/zippie.init /etc/init.d/zippie
cp /old/travel/gl-mt3000/zippie.wrapper /usr/bin/zippie
cd /old/travel/gl-mt3000; cp restart-once.sh deploy-rollback.sh watchdog.sh carrying.sh /etc/zippie/; cd /
chmod +x /etc/init.d/zippie /usr/bin/zippie /etc/zippie/*.sh
cp /new/travel/gl-mt3000/install-watch.sh /etc/zippie/ && chmod +x /etc/zippie/install-watch.sh
echo '* * * * * /etc/zippie/watchdog.sh' | crontab -
crond
"""

SETTINGS = """
[policy]
mode = "aggregate"
datapath = "packet"
datapath_impl = "go"
transport_port = 51830
home_port = 51902
probe_interval_ms = 1000

[agent]
state_dir = "/etc/zippie/state"
run_dir = "/run/zippie"

[[paths]]
name = "ethernet"
tier = 1
match = { type = "interface", interface = "WANDEV" }
"""


def sh(*args, check=True, timeout=300, stdin=None):
    done = subprocess.run(
        args, capture_output=True, text=True, timeout=timeout, input=stdin
    )
    if check and done.returncode:
        raise SystemExit(
            f"{args[:6]} failed\n{done.stdout[-1500:]}\n{done.stderr[-2500:]}"
        )
    return done.stdout


def on(name, script, **kw):
    return sh("docker", "exec", "-i", f"rb-{name}", "sh", "-c", script, **kw)


def behind(name, *command):
    sh("docker", "exec", "-d", f"rb-{name}", *command)


def device_of(name, address):
    return re.search(
        rf"^\d+: (\S+)\s+inet {address}/", on(name, "ip -o -4 addr"), re.M
    ).group(1)


# What a bad version does. The deploy refuses `unloadable` before the restart, so that one
# only comes when its check is passed by.
FAULTS = {
    "dies": "\n\ndef run_agent(*_args, **_named):\n    raise SystemExit(1)\n",
    "unloadable": "\n\nraise SystemExit(1)\n",
}
ALONE = ("good", *FAULTS, "deaf", "late")
POWER = ("power-good", "power-dies", "power-copy")


class Bench:
    def __init__(self, old, new, engine):
        self.old, self.new, self.engine = (
            str(Path(p).resolve()) for p in (old, new, engine)
        )

    def containers(self):
        for name in ("router", "home"):
            with tempfile.TemporaryDirectory() as folder:
                # The host has no legacy tables, so iptables has to be the nftables one.
                # coreutils, because the router's `timeout` is theirs and not busybox's.
                Path(folder, "Dockerfile").write_text(
                    f"FROM {IMAGES.get(name, 'alpine:3.20')}\n"
                    "RUN apk add --no-cache wireguard-tools python3 curl iputils iproute2 iptables "
                    "ip6tables nftables bash coreutils && (apk add --no-cache py3-tomli || (apk add --no-cache "
                    "py3-pip && pip install tomli)) && for t in iptables iptables-save iptables-restore "
                    "ip6tables ip6tables-save ip6tables-restore; do "
                    "ln -sf xtables-nft-multi /sbin/$t; done; iptables -V\n"
                )
                sh("docker", "build", "-q", "-t", f"{IMAGE}-{name}", folder)
        sh("docker", "network", "create", "--subnet", "203.0.113.0/24", "rb-wan")
        sh("docker", "network", "create", "--subnet", "192.0.2.0/24", "rb-lan")
        for name in ("far", "home", "router", "device"):
            net, address = (
                ("rb-wan", WAN[name]) if name in WAN else ("rb-lan", LAN[name])
            )
            sh(
                *(
                    "docker",
                    "run",
                    "-d",
                    "--init",
                    "--name",
                    f"rb-{name}",
                    "--privileged",
                ),
                *(
                    "--network",
                    net,
                    "--ip",
                    address,
                    "--sysctl",
                    "net.ipv4.ip_forward=1",
                ),
                *("-v", f"{self.old}:/old:ro", "-v", f"{self.new}:/new:ro"),
                *(
                    "-v",
                    f"{self.engine}:/engine:ro",
                    f"{IMAGE}-{name if name == 'router' else 'home'}",
                    "sleep",
                    "7200",
                ),
            )
        sh("docker", "network", "connect", "--ip", LAN["router"], "rb-lan", "rb-router")

    def far(self):
        on(
            "far",
            f"ip addr add {FAR}/32 dev lo; for a in {ASKED}; do ip addr add $a/32 dev lo; done; sysctl -qw net.ipv4.conf.all.send_redirects=0 "
            "net.ipv4.conf.eth0.send_redirects=0",
        )
        behind("far", "python3", "-c", HOST, FAR)

    def home(self):
        on(
            "home",
            f"""set -e
            ip route add {FAR}/32 via {WAN["far"]}
            for a in {ASKED}; do ip route add $a/32 via {WAN["far"]}; done
            install -m 0755 /old/deploy/oke/zippie-home/zippie_home.py /usr/local/bin/zippie-home
            export ZIPPIE_HOME_STATE=/var/lib/zippie ZIPPIE_TRANSPORT_PORT=51931 ZIPPIE_TRANSPORT_PUBLIC_PORTS=51902
            zippie-home init --public-endpoint {WAN["home"]} --ports 51900,51901,51902,51903 >/dev/null
            zippie-home add-client car --paths ethernet >/dev/null
            zippie-home up""",
        )
        behind(
            "home",
            "sh",
            "-c",
            "PYTHONPATH=/old/deploy/oke/zippie-home/zippie-pkg:/old/travel/bond-agent exec python3 -B "
            "-m zippie.home_transport --listen-port 51931 --wg-server-port 51900 > /run/transport 2>&1",
        )

    def router(self):
        bundle = on("home", "cat /var/lib/zippie/clients/car.client.json")
        wan = device_of("router", WAN["router"])
        on("router", OPENWRT)
        self.put("/old", "")
        on("router", "umask 077; cat > /etc/zippie/car.json", stdin=bundle)
        on("router", "zippie import /etc/zippie/car.json --force")
        home = json.loads(bundle)["home"]
        settings = (
            f'[home]\nendpoint = "{WAN["home"]}"\nports = [51900, 51901, 51902, 51903]\n'
            f'server_public_key = "{home["server_public_key"]}"\npersistent_keepalive = 3\n'
        ) + SETTINGS.replace("WANDEV", wan)
        on("router", "cat > /etc/zippie/zippie.toml", stdin=settings)
        self.wan = wan
        self.uplink()
        on("device", f"ip route add {FAR}/32 via {LAN['router']}")

    def uplink(self):
        """What the vendor's firmware does before the agent starts."""
        wan = self.wan
        on(
            "router",
            f"""ip route del default; ip route add default via {WAN["far"]} dev {wan} metric 20
            iptables -t nat -A POSTROUTING -o {wan} -j MASQUERADE
            tc qdisc replace dev {wan} root netem delay 100ms || echo no delay""",
        )

    def put(self, tree, name):
        """The files of an install, and the import check that leaves them compiled."""
        on(
            "router",
            f"""set -e; mkdir -p {LIVE}{name}/bin
            cp {tree}/travel/bond-agent/zippie/*.py {LIVE}{name}/
            [ -e {LIVE}{name}/bin/zippie-datapath ] || cp /engine {LIVE}{name}/bin/zippie-datapath
            rm -rf {LIVE}{name}/__pycache__""",
        )
        if not name:
            on(
                "router",
                "PYTHONPATH=/opt/zippie-agent python3 -c 'import zippie.agent, zippie.telemetry'",
            )

    def load(self):
        text = on(
            "router",
            "cd /opt/zippie-agent; python3 -B -c 'import time; a=time.time(); import zippie.cli, "
            "zippie.agent; print(time.time()-a)'",
        )
        return float(text)

    def as_slow_as(self, seconds):
        cores = 1.0
        for _ in range(4):
            sh("docker", "update", "--cpus", f"{cores:.3f}", "rb-router")
            took = min(self.load() for _ in range(3))
            if abs(took - seconds) < 0.15 * seconds:
                break
            cores = min(2.0, max(0.03, cores * took / seconds))
        return cores, took

    def answers(self):
        rows = [ln.split() for ln in on("device", "cat /run/answers").splitlines()]
        return [r for r in rows if len(r) == (3 if r[0] == "new" else 2)]

    def settled(self, since, within, over="bond"):
        """Until new connections go over the bond (or anything) for five seconds without a gap."""
        end = time.time() + within
        while time.time() < end:
            time.sleep(1)
            last = [
                r
                for r in self.answers()
                if r[0] == "new" and float(r[1]) > time.time() - 6.5
            ]
            good = [r for r in last if over == "any" or r[2] == WAN["home"]]
            if time.time() - since > 12 and len(good) == len(last) >= 48:
                return
        self.look()
        raise SystemExit(
            f"new connections did not settle over {over} within {within} s"
        )

    def look(self):
        print(
            on(
                "router",
                "tail -60 /run/agent.log; echo; tail -20 /run/log; ip route; ip rule; wg show | grep -v key",
                check=False,
            )
        )
        print(on("home", "tail -5 /run/transport; wg show | grep -v key", check=False))
        print(on("device", "tail -4 /run/answers", check=False))

    def read(self, since, until):
        rows = [r for r in self.answers() if since - 0.5 <= float(r[1]) <= until]
        new = [(float(r[1]), r[2]) for r in rows if r[0] == "new"]
        kept = [float(r[1]) for r in rows if r[0] == "open"]
        gap = max(
            (b[0] - a[0], a[0] - since) for a, b in zip(new, new[1:], strict=False)
        )
        out = sum(
            (
                b[0] - a[0]
                for a, b in zip(new, new[1:], strict=False)
                if b[0] - a[0] > 0.35
            ),
            0.0,
        )
        plain = sum((0.1 for _, who in new if who != WAN["home"]), 0.0)
        back = [t for t, who in new if who != WAN["home"]]
        pause = max(
            (b - a for a, b in zip(kept, kept[1:], strict=False)), default=float("nan")
        )
        return {
            "longest gap": gap[0],
            "all gaps": out,
            "on the plain uplink": plain,
            "bond back after": (max(back) if back else since + gap[1] + gap[0]) - since,
            "open connection": "lost"
            if any(r[0] == "lost" for r in rows)
            else "silent"
            if not kept or until - kept[-1] > 5
            else f"{pause:.1f} s pause",
        }

    def measured(self, script, over="bond", within=120):
        since = time.time()
        on("router", script)
        self.settled(since, within, over)
        return self.read(since, time.time())

    def snapshot(self):
        on(
            "router",
            f"rm -rf {LIVE}.deploy-rollback; cp -a {LIVE} {LIVE}.deploy-rollback; "
            "cp /etc/zippie/zippie.toml /etc/zippie/zippie.toml.deploy-rollback",
        )

    def fresh_device(self):
        on("device", "pkill -f [s]electors; rm -f /run/answers; true")
        behind("device", "python3", "-c", DEVICE, FAR)

    def rounds(self, rounds, say):
        for n in range(1, rounds + 1):
            self.fresh_device()
            self.snapshot()
            self.put("/new", "")
            say("install", n, self.measured("sh /etc/zippie/restart-once.sh"))
            self.fresh_device()
            time.sleep(3)
            say("way back", n, self.measured("sh /etc/zippie/deploy-rollback.sh"))

    def by_itself(self, say, fault):
        """An install as the deploy leaves it, and then nobody touches the router."""
        self.fresh_device()
        self.snapshot()
        self.at(600, "/etc/zippie/deploy-rollback.sh")
        self.put("/new", "")
        # The scripts that the deploy brings before the restart.
        on(
            "router",
            "cd /new/travel/gl-mt3000; cp restart-once.sh deploy-rollback.sh install-watch.sh watchdog.sh /etc/zippie/",
        )
        broken = fault != "good"
        if fault in FAULTS:
            on("router", f"cat >> {LIVE}/agent.py", stdin=FAULTS[fault])
        print(on("router", "/etc/zippie/install-watch.sh arm"), flush=True)
        self.at(70, "/etc/zippie/restart-once.sh")
        since = time.time()
        while "restart-once" in on("router", "crontab -l"):
            time.sleep(0.5)
        since = time.time()
        # The legs answer and the route is there, but nothing gets through.
        deaf = "for c in OUTPUT FORWARD; do iptables -%s $c -o pbz0 -j DROP; done"
        if fault == "late":
            self.until(since, 480, "! crontab -l | grep -q deploy-rollback")
            since = time.time()
        if fault in ("deaf", "late"):
            on("router", deaf % "I")
        if broken:
            log = "/etc/zippie/state/install-watch.log"
            self.until(since, 480, f"grep -q 'GOING BACK' {log}")
            if fault in ("deaf", "late"):
                on("router", deaf % "D")
            self.settled(time.time(), 120)
        else:
            self.until(since, 480, "! crontab -l | grep -q deploy-rollback")
            print(on("router", "ping -c 2 1.1.1.1; ip route get 1.1.1.1", check=False))
        say(
            f"nobody there, {fault}",
            1,
            self.read(since, time.time()),
        )
        print(
            on(
                "router",
                "cat /etc/zippie/state/install-watch.log; crontab -l; grep -v '^[^ ]* *$' /run/log | tail -40",
            ),
            flush=True,
        )
        # Green must mean that the router judged right, not only that it did something.
        back = "GOING BACK" in on("router", "cat /etc/zippie/state/install-watch.log")
        same = on(
            "router",
            f"for v in new old; do if cmp -s {LIVE}/agent.py /$v/travel/bond-agent/zippie/agent.py; then echo $v; fi; done",
        ).strip()
        disabled = on("router", "if [ -e /run/disabled ]; then echo yes; fi").strip()
        if disabled or back != broken or same != ("old" if broken else "new"):
            self.look()
            raise SystemExit(
                f"judged wrong: went back {back}, the files are '{same}', disabled '{disabled}'"
            )
        if not broken:
            on(
                "router",
                "crontab -l | grep -v install-watch | crontab -; sh /etc/zippie/deploy-rollback.sh",
            )
            self.settled(time.time(), 120)

    def pull_the_plug(self, dark):
        """No power for `dark` seconds. The router's clock has no battery: it wakes up where
        it was, and jumps when the network has told it the time, after the agent's start."""
        sh("docker", "kill", "rb-router")
        gone, since = time.time(), time.monotonic()
        time.sleep(dark)
        try:
            sh("date", "-s", f"@{gone:.0f}")
            up = time.monotonic()
            sh("docker", "start", "rb-router")
            on("router", "rm -rf /run/* /tmp/*; mkdir -p /run/zippie /run/lock")
            if device_of("router", WAN["router"]) != self.wan:
                lan = device_of("router", WAN["router"])
                on(
                    "router",
                    f"ip link set {lan} down; ip link set {self.wan} down; ip link set {self.wan} name swap; "
                    f"ip link set {lan} name {self.wan}; ip link set swap name {lan}; "
                    f"ip link set {lan} up; ip link set {self.wan} up",
                )
            self.uplink()
            time.sleep(max(0, up + 25 - time.monotonic()))
            on("router", "crond")
            time.sleep(max(0, up + 62 - time.monotonic()))
            on("router", "/etc/init.d/zippie start")
            time.sleep(max(0, up + 80 - time.monotonic()))
        finally:
            sh("date", "-s", f"@{gone + time.monotonic() - since:.0f}")
        print(f"dark for {dark} s, then the clock jumped by as much", flush=True)
        return gone

    def power(self, say, case):
        self.fresh_device()
        self.snapshot()
        half = case == "power-copy"
        # For the half copy the clock's minute comes while the router is dark.
        self.at(180 if half else 600, "/etc/zippie/deploy-rollback.sh")
        on(
            "router",
            "cd /new/travel/gl-mt3000; cp restart-once.sh deploy-rollback.sh install-watch.sh watchdog.sh /etc/zippie/",
        )
        if half:
            on(
                "router",
                f"""cd /new/travel/bond-agent/zippie; n=$(ls *.py | wc -l)
                for f in $(ls *.py | head -n $((n / 2))); do cp $f {LIVE}/; done
                f=$(ls *.py | sed -n "$((n / 2 + 1))p"); head -c 700 $f > {LIVE}/$f; echo "cut in $f" """,
            )
        else:
            self.put("/new", "")
            if case == "power-dies":
                on("router", f"cat >> {LIVE}/agent.py", stdin=FAULTS["dies"])
            print(on("router", "/etc/zippie/install-watch.sh arm"), flush=True)
            self.at(70, "/etc/zippie/restart-once.sh")
            while "restart-once" in on("router", "crontab -l"):
                time.sleep(0.5)
            time.sleep(60)
        gone = self.pull_the_plug(240 if half else 120)
        self.fresh_device()
        self.until(time.time(), 900, "! crontab -l | grep -q deploy-rollback")
        self.settled(time.time(), 180)
        say(f"plug pulled, {case[6:]}", 1, self.read(time.time() - 10, time.time()))
        print(f"clock gone and bond back {time.time() - gone:.0f} s after the cut")
        same = on(
            "router",
            f"""for v in new old; do ok=1; for f in /$v/travel/bond-agent/zippie/*.py; do
            cmp -s $f {LIVE}/${{f##*/}} || ok=; done; [ -z "$ok" ] || echo $v; done""",
        ).split()
        print(
            f"the files are {same}\n",
            on(
                "router",
                "cat /etc/zippie/state/install-watch.log /etc/zippie/state/deploy-rollback.fired; crontab -l; "
                "grep -v '^[^ ]* *$' /run/log | tail -30",
                check=False,
            ),
            flush=True,
        )
        # A good version may stay or go back when the clock's minute comes first. Both are whole.
        wanted = (["new"], ["old"]) if case == "power-good" else (["old"],)
        if same not in wanted or "watchdog.sh" not in on("router", "crontab -l"):
            self.look()
            raise SystemExit(f"{case}: the files are {same}")

    def at(self, seconds, command):
        when = time.gmtime(time.time() + seconds)
        on(
            "router",
            f"(crontab -l; echo '{when.tm_min} {when.tm_hour} * * * {command}') | crontab -",
        )

    def until(self, since, within, test):
        while time.time() - since < within:
            if on("router", f"if {test}; then echo yes; fi").strip():
                return
            time.sleep(2)
        raise SystemExit(f"not within {within} s: {test}")


def main():
    old, new, engine, load, rounds = sys.argv[1:6]
    part = sys.argv[6] if len(sys.argv) > 6 else "all"
    if part not in ("all", "rounds", *ALONE, *POWER):
        raise SystemExit(f"no such part: {part}")
    bench, table = Bench(old, new, engine), []

    def say(speed):
        def row(what, n, found):
            cells = [v if isinstance(v, str) else f"{v:.1f} s" for v in found.values()]
            if not table:
                table.extend(
                    [
                        "| router | step | round | " + " | ".join(found) + " |",
                        "|---" * 8 + "|",
                    ]
                )
            table.append(f"| {speed} | {what} | {n} | " + " | ".join(cells) + " |")
            print(table[-1], flush=True)

        return row

    try:
        bench.containers()
        bench.far()
        bench.home()
        bench.router()
        bench.fresh_device()
        on("router", "/etc/init.d/zippie start")
        bench.settled(time.time(), 90)
        print("the bond carries", flush=True)
        if part in ("all", "rounds"):
            bench.rounds(1, say("full speed"))
        cores, took = bench.as_slow_as(float(load))
        slow = f"{cores:.2f} cores, agent loads in {took:.1f} s"
        if part in ("all", "rounds"):
            bench.rounds(int(rounds), say(slow))
        for name in ALONE:
            if part in ("all", name):
                bench.by_itself(say(slow), name)
        for name in POWER:
            if part in ("all", name):
                bench.power(say(slow), name)
    except BaseException:
        bench.look()
        raise
    finally:
        print("\n".join(table))
        if os.environ.get("BENCH_SUMMARY"):
            Path(os.environ["BENCH_SUMMARY"]).write_text("\n".join(table) + "\n")


if __name__ == "__main__":
    main()
