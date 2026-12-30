#!/usr/bin/env python3
"""Compare the two packet engines on one machine: throughput and processor time.

Each engine carries the same load, one after the other, through the same
`make_datapath` call the agent makes. The load is a closed loop: a burst goes in
and the next one waits until it has come out, so nothing overflows and both
engines carry every frame.

READ THE PROCESSOR TIME FIRST. This script is one Python process, and a fast
engine spends much of its time waiting for it. `busy` says how much of one
processor the engine used: near 1.0 for Python, which has one packet thread,
means the engine was the limit; well under 1.0 means the script was, and the
frames per second are then a floor. Microseconds per frame hold either way.

The figure covers every process of the engine. For Go that includes the Python
supervisor that polls it.

    python3 tools/engine_comparison.py --go-binary PATH [--seconds 5] [--json]

Linux only (/proc). Authentication is off. Numbers compare only within one run on
one machine, and say nothing about radio links.
"""

from __future__ import annotations

import argparse
import json
import multiprocessing
import os
import socket
import struct
import sys
import tempfile
import threading
import time
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from zippie.datapath import Frame
from zippie.datapath_port import LinkEndpoint, make_datapath
from zippie.go_datapath import GoEngine

PAYLOAD = 1263  # The size loopback_throughput.py and the Go benchmark use.
LEGS = 2
BURST = 32
_TICKS_PER_S = os.sysconf("SC_CLK_TCK")


def _udp(timeout_s: float = 1.0) -> socket.socket:
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 1 << 21)
    sock.bind(("127.0.0.1", 0))
    sock.settimeout(timeout_s)
    return sock


def _engine_process(impl, local, remotes, binary, socket_path, ready, stop):
    datapath = make_datapath(
        impl, local, go_engine=GoEngine(socket_path=Path(socket_path), binary=Path(binary))
    )
    thread = threading.Thread(target=datapath.run, daemon=True)
    thread.start()
    links = [LinkEndpoint(i, f"leg{i}", None, remote) for i, remote in enumerate(remotes)]
    deadline = time.monotonic() + 10
    while not all(datapath.add_link(link) for link in links):
        if time.monotonic() > deadline:
            raise RuntimeError(f"the {impl} engine did not take its legs")
        time.sleep(0.05)
    # The far end learns where each leg sends from.
    datapath.send_keepalives()
    ready.put(datapath.engine)
    stop.wait()
    ready.put(datapath.engine)
    datapath.close()
    thread.join(timeout=5)


def _cpu_s(root: int) -> float:
    """Processor seconds used so far by `root` and its child processes."""
    total = 0
    for entry in Path("/proc").iterdir():
        if not entry.name.isdigit():
            continue
        try:
            # The name in brackets may hold spaces; the fields start after it.
            fields = (entry / "stat").read_text(encoding="ascii").rpartition(")")[2].split()
        except (FileNotFoundError, ProcessLookupError):
            continue  # It ended while we were looking.
        if root in (int(entry.name), int(fields[1])):
            total += int(fields[11]) + int(fields[12])
    return total / _TICKS_PER_S


def _drain(sock: socket.socket, want: int) -> int:
    got = 0
    while got < want:
        try:
            raw = sock.recv(65535)
        except socket.timeout:
            break
        if len(raw) >= PAYLOAD:
            got += 1
    return got


def _upload(client, legs, _peers, seconds):
    """WireGuard's side in, the legs out. The scheduler picks the leg."""
    packet = struct.pack("<I", 4) + b"\0" * (PAYLOAD - 4)
    for leg in legs:
        leg.setblocking(False)
    sent = got = 0
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        for _ in range(BURST):
            client.send(packet)
        sent += BURST
        patience = time.monotonic() + 1.0
        waiting = BURST
        while waiting > 0 and time.monotonic() < patience:
            for leg in legs:
                try:
                    while waiting > 0:
                        waiting -= len(leg.recv(65535)) >= PAYLOAD
                except BlockingIOError:
                    continue
        got += BURST - waiting
    return sent, got


def _download(client, legs, peers, seconds):
    """The legs in, WireGuard's side out, with the frames shared in turn."""
    payload = struct.pack("<I", 4) + b"\0" * (PAYLOAD - 4)
    # One frame alone sets where the stream starts. In a burst the second leg's
    # frame could arrive first, and the engine would rightly drop this one.
    legs[0].sendto(Frame(0, 0, payload, epoch=7).pack(), peers[0])
    got = _drain(client, 1)
    sent = 1
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        for _ in range(BURST):
            leg = sent % LEGS
            legs[leg].sendto(Frame(sent, leg, payload, epoch=7).pack(), peers[leg])
            sent += 1
        got += _drain(client, BURST)
    return sent, got


def measure(impl: str, direction: str, seconds: float, binary: str) -> dict:
    legs = [_udp() for _ in range(LEGS)]
    client = _udp()
    with _udp() as probe:
        local = probe.getsockname()
    context = multiprocessing.get_context("spawn")
    ready, stop = context.Queue(), context.Event()
    with tempfile.TemporaryDirectory(prefix="zc") as directory:
        process = context.Process(
            target=_engine_process,
            args=(
                impl,
                local,
                [leg.getsockname() for leg in legs],
                binary,
                f"{directory}/datapath.sock",
                ready,
                stop,
            ),
        )
        process.start()
        try:
            ready.get(timeout=30)
            peers = [leg.recvfrom(65535)[1] for leg in legs]
            client.connect(local)
            # The engine sends down to whoever last spoke to it.
            client.send(struct.pack("<I", 4) + b"\0" * (PAYLOAD - 4))
            time.sleep(0.2)
            for leg in legs:
                leg.setblocking(False)
                try:
                    while leg.recv(65535):
                        pass
                except BlockingIOError:
                    leg.settimeout(1.0)
            load = _upload if direction == "up" else _download
            cpu, start = _cpu_s(process.pid), time.monotonic()
            sent, got = load(client, legs, peers, seconds)
            wall, cpu = time.monotonic() - start, _cpu_s(process.pid) - cpu
            stop.set()
            engine = ready.get(timeout=30)
        finally:
            stop.set()
            process.join(timeout=10)
            if process.is_alive():
                process.kill()
                process.join()
            for sock in (*legs, client):
                sock.close()
    if engine != impl:
        raise RuntimeError(f"asked for {impl} and measured {engine}")
    return {
        "engine": engine,
        "direction": direction,
        "frames_sent": sent,
        "frames": got,
        "frames_per_s": round(got / wall),
        "mbit_per_s": round(got * PAYLOAD * 8 / wall / 1e6, 1),
        "cpu_us_per_frame": round(cpu / got * 1e6, 2) if got else None,
        "busy": round(cpu / wall, 2),
    }


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--go-binary", required=True, help="a zippie-datapath built for this machine")
    ap.add_argument("--seconds", type=float, default=5.0)
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args()
    rows = [
        measure(impl, direction, args.seconds, args.go_binary)
        for direction in ("up", "down")
        for impl in ("python", "go")
    ]
    if args.json:
        print(json.dumps(rows, indent=2))
        return 0
    print("direction  engine   frames/s    Mbit/s  us cpu/frame   busy   lost")
    for row in rows:
        print(
            f"{row['direction']:<9}  {row['engine']:<6} {row['frames_per_s']:>10}"
            f"{row['mbit_per_s']:>10}{row['cpu_us_per_frame']:>14}{row['busy']:>7}"
            f"{row['frames_sent'] - row['frames']:>7}"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
