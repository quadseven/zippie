#!/usr/bin/env python3
"""Plays the upload hold (zippie/upload_hold.py, upload_queue.py) on the router of
router-restart-bench.py, with the kernel's own queues, before anybody switches it on.

The router's uplink is a line of 10 Mbit/s with a long queue, and the hotspot stands behind
it, so an upload makes the first hop slow as it does on a full radio.

1. Without the hold and with it: how a small stream fares beside an upload.
2. A line with room, and a slow line without an upload: no hold.
3. A download on the slow line: as fast as without.
4. The line gets slower: held. The upload ends: let go.
5. The hotspot answers no more: let go. The trial's queue stands: left alone.
6. The agent is killed while it holds: the watchdog takes the hold away.
7. The same, then the way back to an agent and a watchdog that know no hold: gone.

It cannot show a radio, nor a second leg, nor the vendor's own shell.

Usage: sudo python3 upload-hold-bench.py OLD_TREE NEW_TREE ENGINE
"""

import importlib.util
import json
import os
import re
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
spec = importlib.util.spec_from_file_location("bench", HERE / "router-restart-bench.py")
base = importlib.util.module_from_spec(spec)
spec.loader.exec_module(base)
on, behind, FAR = base.on, base.behind, base.FAR

LINE = 10.0  # Mbit/s
SLOW_MS = 100.0  # above the line's rest

# 7001 takes an upload, 7002 gives a download. The first three seconds are not counted.
SINK = """
import socket, threading, time
def take(c):
    got, start, last = 0, None, 0
    try:
        while data := c.recv(65536):
            last = time.time(); start = start or last
            if last - start > 3: got += len(data)
    except OSError: pass
    if got: open("/run/upload", "w").write(str(got * 8 / 1e6 / (last - start - 3)))
# A thread for each: one that was cut off with its agent never ends.
def up():
    s = socket.create_server(("", 7001))
    while True: threading.Thread(target=take, args=(s.accept()[0],), daemon=True).start()
def give(c):
    try:
        while True: c.sendall(b"x" * 65536)
    except OSError: pass
threading.Thread(target=up, daemon=True).start()
s = socket.create_server(("", 7002))
while True: threading.Thread(target=give, args=(s.accept()[0],), daemon=True).start()
"""
# Seconds, and Mbit/s or 0 for all it can.
UPLOAD = """
import socket, sys, time
s = socket.create_connection((sys.argv[1], 7001), 5); start = time.time(); sent = 0
long, rate = float(sys.argv[2]), float(sys.argv[3]) * 1e6 / 8
while (now := time.time()) - start < long:
    if rate and sent > rate * (now - start): time.sleep(0.005); continue
    s.sendall(b"x" * 16384); sent += 16384
"""
DOWNLOAD = """
import socket, sys, time
s = socket.create_connection((sys.argv[1], 7002), 5); start = time.time(); got = 0
while (now := time.time()) - start < 20:
    data = s.recv(65536)
    if now - start > 5: got += len(data)
print(got * 8 / 1e6 / 15)
"""


def must(what, true, seen=""):
    print(f"{'ok  ' if true else 'FAIL'} {what}", flush=True)
    if not true:
        raise SystemExit(f"{what}\n{seen}")


def wait(within, test):
    end = time.time() + within
    while time.time() < end:
        if test():
            return True
        time.sleep(1)
    return False


def queue():
    return on("router", "tc qdisc show dev pbz0", check=False)


def held():
    return "qdisc htb 7a: root" in queue()


def status():
    return json.loads(on("router", "curl -sm 5 http://127.0.0.1:8787/api/status"))


def says():
    return status()["upload_hold"]


def on_go():
    """A new agent whose engine refuses its settings goes on with Python and stays up."""
    engine = status()["datapath_engine"]
    must(f"the engine that carries the bond is go: {engine}", engine == "go")


class Play:
    def __init__(self, bench):
        self.bench, self.rows = bench, []

    def line(self, mbit, delay=5):
        """The router's uplink. Its queue holds 1000 packets, 1.2 s at 10 Mbit/s."""
        on(
            "router",
            f"tc qdisc replace dev {self.bench.wan} root netem delay {delay}ms "
            f"rate {mbit}mbit limit 1000",
        )

    def agent(self, hold):
        """The new agent, with its own service file and watchdog."""
        on("router", "/etc/init.d/zippie stop", check=False)
        on(
            "router",
            f"""set -e; cd /new/travel/gl-mt3000
            cp zippie.init /etc/init.d/zippie; cp watchdog.sh deploy-rollback.sh /etc/zippie/
            chmod +x /etc/init.d/zippie /etc/zippie/*.sh
            sed -i '/^upload_hold/d; s/^\\[policy\\]$/[policy]\\nupload_hold = {str(hold).lower()}/' /etc/zippie/zippie.toml
            grep -A1 '^.policy.$' /etc/zippie/zippie.toml""",
        )
        self.bench.put("/new", "")
        self.bench.fresh_device()
        start = time.time()
        on("router", "/etc/init.d/zippie start")
        self.bench.settled(start, 90)

    def upload(self, seconds, mbit=0):
        behind("device", "python3", "-c", UPLOAD, FAR, str(seconds), str(mbit))

    def beside(self, what, seconds, mbit=0):
        """What arrived of an upload, and the pings of a small stream beside it."""
        on("far", "rm -f /run/upload")
        rest = self.pings(10)
        rest = sorted(rest)[len(rest) // 2]
        self.upload(seconds, mbit)
        time.sleep(3)
        times = self.pings(round((seconds - 5) * 5))
        must(
            "the upload arrived",
            wait(40, lambda: on("far", "cat /run/upload 2>/dev/null || true").strip()),
        )
        arrived = float(on("far", "cat /run/upload"))
        slow = sum(t > rest + SLOW_MS for t in times) / len(times)
        times.sort()
        self.rows.append((what, arrived, times[len(times) // 2], times[-1], slow))
        print(self.rows[-1], says(), flush=True)
        on_go()
        return arrived, slow

    @staticmethod
    def pings(count):
        out = on(
            "device", f"ping -c {count} -i 0.2 -W 5 {FAR}", check=False, timeout=400
        )
        times = [float(t) for t in re.findall(r"time=([\d.]+)", out)]
        # A lost one is a slow one.
        return times + [5000.0] * (count - len(times))

    def hold_now(self, what):
        on("device", "pkill -f [7]001; true")
        self.upload(60)
        must(what, wait(20, held), queue() + str(says()))

    def quiet(self):
        """The last upload is over and nothing is held."""
        on("device", "pkill -f [7]001; true")
        must(
            "let go when the upload is over", wait(40, lambda: not held()), str(says())
        )
        time.sleep(3)

    def all(self):
        behind("far", "python3", "-c", SINK)
        # Without a limit a download's own answers would fill the uplink.
        home = base.device_of("home", base.WAN["home"])
        on("home", f"tc qdisc replace dev {home} root netem rate 50mbit limit 1000")
        # 1.
        self.agent(False)
        self.line(LINE)
        plain, plain_slow = self.beside("line of 10, no hold", 40)
        must(
            "switched off it says nothing and holds nothing",
            says() is None and not held(),
        )
        down = float(on("device", f"python3 -c '{DOWNLOAD}' {FAR}"))
        self.agent(True)
        self.line(LINE)
        time.sleep(5)
        got, slow = self.beside("line of 10, hold", 90)
        must("it was held", says()["holds"] >= 1, str(says()))
        must("the jam is real without the hold", plain_slow > 0.5, str(self.rows))
        must(
            "less than half as many slow pings with it",
            slow < plain_slow / 2,
            str(self.rows),
        )
        must("70 percent of the line or more", got >= 0.7 * plain, str(self.rows))
        self.quiet()

        # 2.
        before = says()["holds"]
        self.line(100)
        time.sleep(5)
        got, _ = self.beside("line of 100, upload of 30", 20, 30)
        must("room on the line: no hold", says()["holds"] == before, str(says()))
        must("room on the line: the upload is whole", got > 28, str(self.rows))
        self.line(LINE, 200)
        time.sleep(15)
        must("slow without an upload: no hold", says()["holds"] == before, str(says()))

        # 3. The far end's line is the slow one now, the answers go over ours.
        self.line(LINE)
        time.sleep(5)
        after = float(on("device", f"python3 -c '{DOWNLOAD}' {FAR}"))
        print(f"download {down:.1f} without the hold, {after:.1f} with it", flush=True)
        must("a download is as fast as without", after > 0.85 * down, f"{down} {after}")

        # 4.
        self.quiet()
        self.line(20)
        self.upload(40, 12)
        time.sleep(8)
        must("12 on a line of 20: no hold", not held(), str(says()))
        self.line(5)
        start = time.time()
        must("the line falls to 5: held", wait(10, held), str(says()))
        print(f"held after {time.time() - start:.1f} s", flush=True)
        self.line(20)
        self.quiet()

        # 5.
        self.line(LINE)
        self.hold_now("held before the hotspot falls silent")
        on("far", "iptables -I INPUT -p icmp -s " + base.WAN["router"] + " -j DROP")
        must("no answer: let go", wait(12, lambda: not held()), str(says()))
        on("far", "iptables -D INPUT -p icmp -s " + base.WAN["router"] + " -j DROP")
        self.quiet()
        on(
            "router",
            """set -e; tc qdisc add dev pbz0 root handle 7: htb default 1
            tc class add dev pbz0 parent 7: classid 7:1 htb rate 50mbit burst 60k
            tc qdisc add dev pbz0 parent 7:1 fq_codel noecn""",
        )
        self.upload(15)
        time.sleep(14)
        must("the trial's queue is left alone", "qdisc htb 7: root" in queue(), queue())
        on("router", "tc qdisc del dev pbz0 root handle 7:")
        on("device", "pkill -f [7]001; true")
        # Somebody else's queue is looked at again after half a minute.
        time.sleep(35)

        # 6. Nobody starts it again, so only the watchdog can.
        self.kill_while_held()
        start = time.time()
        must("the watchdog takes it away", wait(100, lambda: not held()), queue())
        print(f"gone after {time.time() - start:.0f} s", flush=True)
        self.agent(True)
        must("a new agent starts free", not held(), queue())

        # 7. The snapshot is the old agent, as an install leaves it.
        on("router", "/etc/init.d/zippie stop", check=False)
        self.bench.put("/old", "")
        self.bench.snapshot()
        self.agent(True)
        self.line(LINE)
        time.sleep(5)
        self.kill_while_held()
        on("router", "crontab -l | grep -v watchdog | crontab -")
        on(
            "router",
            "cp /old/travel/gl-mt3000/watchdog.sh /etc/zippie/watchdog.sh; "
            "chmod +x /etc/zippie/watchdog.sh",
        )
        self.bench.fresh_device()
        start = time.time()
        on("router", "sh /etc/zippie/deploy-rollback.sh", timeout=600)
        must("after the way back it is gone", not held(), queue())
        self.bench.settled(start, 90)
        now = status()
        must("and the old agent runs", "upload_hold" not in now, str(now)[:2000])

    def kill_while_held(self):
        self.hold_now("held before the agent is killed")
        on_go()
        on("router", "kill -9 $(cat /run/supervise.pid) $(cat /run/agent.pid)")
        must("it outlives a killed agent, so somebody has to clear it", held(), queue())


def main():
    bench = base.Bench(*sys.argv[1:4])
    play = Play(bench)
    try:
        bench.containers()
        bench.far()
        bench.home()
        bench.router()
        play.all()
    except BaseException:
        bench.look()
        raise
    finally:
        text = "| | upload Mbit/s | small stream, median ms | worst ms | slow pings |\n"
        text += "|---|---|---|---|---|\n"
        text += "".join(
            f"| {n} | {a:.1f} | {b:.0f} | {c:.0f} | {s:.0%} |\n"
            for n, a, b, c, s in play.rows
        )
        print(text)
        if os.environ.get("BENCH_SUMMARY"):
            Path(os.environ["BENCH_SUMMARY"]).write_text(text)


if __name__ == "__main__":
    main()
