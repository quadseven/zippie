"""The home end says how busy it is, so a ceiling can be placed there or not."""

from __future__ import annotations

import os
import socket
import subprocess
import sys
import threading
import time

import pytest

from zippie.home_transport import LoadMeter, waited_for_core
from zippie.transport import bytes_waiting


@pytest.mark.skipif(sys.platform != "linux", reason="only Linux tells what waits")
def test_unread_datagrams_are_seen_waiting():
    with (
        socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as reader,
        socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as writer,
    ):
        reader.bind(("127.0.0.1", 0))
        assert bytes_waiting(reader) == 0
        writer.sendto(b"x" * 1000, reader.getsockname())
        # The kernel counts its own bookkeeping too, so at least the payload.
        assert bytes_waiting(reader) >= 1000
        reader.recv(2000)
        assert bytes_waiting(reader) == 0


@pytest.mark.skipif(sys.platform != "linux", reason="only Linux tells how long a thread waited")
def test_a_thread_that_shares_its_core_is_seen_waiting():
    me, cores = threading.get_native_id(), os.sched_getaffinity(0)
    os.sched_setaffinity(0, {min(cores)})  # the child inherits it, so both want one core
    rival = subprocess.Popen([sys.executable, "-c", "while True: pass"])
    try:
        before, end = waited_for_core(me), time.monotonic() + 1.0
        while time.monotonic() < end:
            pass
        after = waited_for_core(me)
    finally:
        rival.kill()
        rival.wait()
        os.sched_setaffinity(0, cores)
    # An even split is half of the second. Other work on the core only adds to it.
    assert 0.1 < after[0] - before[0] <= 1.1
    assert after[1] > before[1]


def test_the_line_carries_the_busiest_second_and_starts_again():
    now = {"clock": 0.0, "cpu": 0.0, "waited": 0.0, "turns": 0, "local": 0, "leg": 0}
    meter = LoadMeter(
        local=lambda: now["local"],
        leg=lambda: now["leg"],
        clock=lambda: now["clock"],
        cpu_clock=lambda: now["cpu"],
        waited=lambda: (now["waited"], now["turns"]),
    )

    def second(cores: float, local: int, leg: int, waited: float = 0.0, turns: int = 0) -> None:
        now.update(clock=now["clock"] + 1.0, cpu=now["cpu"] + cores, local=local, leg=leg)
        now["waited"] += waited
        now["turns"] += turns
        meter.sample()

    second(0.1, local=0, leg=500)
    second(0.9, local=4000, leg=0, waited=0.25, turns=500)
    second(0.2, local=1000, leg=0, waited=0.125, turns=50)
    assert meter.take() == {
        "busiest_second_cores": 0.9,
        "most_waited_for_core_ms": 250,
        "most_waited_per_turn_ms": 2.5,  # 125 ms over 50 turns, in the quieter second
        "most_waiting_wireguard_bytes": 4000,
        "most_waiting_leg_bytes": 500,
    }
    second(0.3, local=0, leg=0)
    assert meter.take() == {
        "busiest_second_cores": 0.3,
        "most_waited_for_core_ms": 0,
        "most_waited_per_turn_ms": 0,
        "most_waiting_wireguard_bytes": 0,
        "most_waiting_leg_bytes": 0,
    }


def test_a_late_sample_is_a_rate_and_not_a_sum():
    now = cpu = waited = 0.0
    meter = LoadMeter(
        local=int, leg=int, clock=lambda: now, cpu_clock=lambda: cpu, waited=lambda: (waited, 0)
    )
    now, cpu, waited = 4.0, 2.0, 1.0
    meter.sample()
    line = meter.take()
    assert line["busiest_second_cores"] == 0.5
    assert line["most_waited_for_core_ms"] == 250


def test_a_wait_that_cannot_be_read_is_not_reported_as_zero():
    now = 0.0
    meter = LoadMeter(local=int, leg=int, clock=lambda: now, cpu_clock=float, waited=lambda: None)
    now = 1.0
    meter.sample()
    line = meter.take()
    assert line["most_waited_for_core_ms"] is None
    assert line["most_waited_per_turn_ms"] is None
