#!/usr/bin/env python3
"""Plays upload-cap-trial.sh on the router of router-restart-bench.py, with the kernel's own
queues and a real cron, before anybody runs it on a router.

1. A session that ends while the script waits for cron leaves no cap and the old cron table.
2. The cap holds an upload under its rate, and a small stream beside it stays quick.
3. A second start, while the cap is on, changes nothing.
4. With nobody signed in the cap goes by itself and the cron table is as before.

It cannot show a radio. The container has no uci, so that one answer is a stand-in.

Usage: sudo python3 upload-cap-bench.py OLD_TREE NEW_TREE ENGINE
"""

import importlib.util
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

TRIAL = (HERE / "upload-cap-trial.sh").read_text()
RATE = 5.0  # Mbit/s, the script's own default
OTHERS = "17 3 * * * /bin/true keep-one\n*/5 * * * * /bin/true keep-two\n"

SINK = """
import socket, time
s = socket.create_server(("", 7001))
while True:
    c, _ = s.accept(); got, start = 0, None
    # The first two seconds are the start of the connection and are not counted.
    while data := c.recv(65536):
        now = time.time(); start = start or now
        if now - start > 2: got += len(data); last = now
    if got: open("/run/upload", "w").write(str(got * 8 / 1e6 / (last - start - 2)))
"""
UPLOAD = """
import socket, sys, time
s = socket.create_connection((sys.argv[1], 7001), 5); end = time.time() + 14
while time.time() < end: s.sendall(b"x" * 65536)
"""


def upload():
    """Mbit/s that arrived, and the pings of a small stream beside it in ms."""
    on("far", "rm -f /run/upload")
    behind("device", "python3", "-c", UPLOAD, FAR)
    time.sleep(3)
    out = on("device", f"ping -c 45 -i 0.2 -W 3 {FAR}", check=False)
    end = time.time() + 30
    while not (found := on("far", "cat /run/upload 2>/dev/null || true").strip()):
        if time.time() > end:
            raise SystemExit("the upload did not end")
        time.sleep(1)
    pings = sorted(float(t) for t in re.findall(r"time=([\d.]+)", out))
    if len(pings) < 40:
        raise SystemExit(f"only {len(pings)} of 45 pings came back\n{out[-600:]}")
    return float(found), pings[len(pings) // 2], pings[-1]


def queue():
    return on("router", "tc qdisc show dev pbz0")


def table():
    return on("router", "crontab -l")


def must(what, true, seen=""):
    print(f"{'ok  ' if true else 'FAIL'} {what}", flush=True)
    if not true:
        raise SystemExit(f"{what}\n{seen}")


def as_before():
    left = on("router", "ls /etc/zippie/state | grep upload-cap || true")
    return (
        table() == OTHERS
        and queue().startswith("qdisc noqueue 0: root")
        and not left.strip()
    )


def wait(within, test):
    end = time.time() + within
    while time.time() < end:
        if test():
            return True
        time.sleep(2)
    return False


def play(rows):
    on(
        "router",
        "printf '#!/bin/sh\\necho 0\\n' > /usr/bin/uci; chmod +x /usr/bin/uci; crontab -",
        stdin=OTHERS,
    )
    behind("far", "python3", "-c", SINK)
    must("before: no queue on the bond", as_before(), queue() + table())

    # 1. The shell is killed outright, as when the connection under it is gone.
    on("router", "cat > /run/trial.sh", stdin=TRIAL)
    behind("router", "sh", "-c", "MIN=1 exec sh /run/trial.sh > /run/trial.out 2>&1")
    must(
        "the way back is in cron before the cap",
        wait(20, lambda: "upload-cap" in table())
        and queue().startswith("qdisc noqueue"),
        table() + queue(),
    )
    on("router", "pkill -9 -f '[t]rial.sh'")
    must(
        "session ended while waiting: no cap, and all is as before",
        wait(200, as_before),
        table() + queue(),
    )

    rows.append(("no cap", *upload()))
    # 2. On standard input, as it goes over ssh.
    start = time.time()
    out = on("router", "MIN=3 sh -s", stdin=TRIAL)
    print(out, flush=True)
    must(
        "the cap is on",
        "CAP ON" in out and queue().startswith("qdisc htb 7: root"),
        out + queue(),
    )
    rows.append((f"cap {RATE:.0f} Mbit/s", *upload()))
    must(
        "the upload stays under the cap, and uses it",
        0.6 * RATE < rows[-1][1] <= RATE,
        str(rows),
    )
    must("without the cap it was faster", rows[0][1] > 1.5 * RATE, str(rows))
    must(
        "the small stream does not wait behind the upload", rows[-1][3] < 400, str(rows)
    )

    # 3.
    before = table()
    again = on("router", "MIN=3 sh -s || true", stdin=TRIAL)
    must(
        "a second start changes nothing",
        "another change is under way" in again and table() == before,
        again + table(),
    )
    must(
        "the agent leaves the cap alone",
        queue().startswith("qdisc htb 7: root"),
        queue(),
    )

    # 4.
    must("the cap goes by itself", wait(270, as_before), table() + queue())
    took = time.time() - start
    must(f"after {took:.0f} s, 180 were ordered", 170 < took < 250)
    rows.append(("after it", *upload()))
    must("the line is as fast as before", rows[-1][1] > 1.5 * RATE, str(rows))


def main():
    bench, rows = base.Bench(*sys.argv[1:4]), []
    try:
        bench.containers()
        bench.far()
        bench.home()
        bench.router()
        bench.fresh_device()
        on("router", "/etc/init.d/zippie start")
        bench.settled(time.time(), 90)
        print("the bond carries", flush=True)
        play(rows)
    except BaseException:
        bench.look()
        raise
    finally:
        text = "| | upload Mbit/s | small stream, median ms | worst ms |\n|---|---|---|---|\n"
        text += "".join(
            f"| {n} | {a:.1f} | {b:.0f} | {c:.0f} |\n" for n, a, b, c in rows
        )
        print(text)
        if os.environ.get("BENCH_SUMMARY"):
            Path(os.environ["BENCH_SUMMARY"]).write_text(text)


if __name__ == "__main__":
    main()
