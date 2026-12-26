"""The home end says how busy it is, so a ceiling can be placed there or not."""

from __future__ import annotations

import socket
import sys

import pytest

from zippie.home_transport import LoadMeter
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


def test_the_line_carries_the_busiest_second_and_starts_again():
    now = {"clock": 0.0, "cpu": 0.0, "local": 0, "leg": 0}
    meter = LoadMeter(
        local=lambda: now["local"],
        leg=lambda: now["leg"],
        clock=lambda: now["clock"],
        cpu_clock=lambda: now["cpu"],
    )

    def second(cores: float, local: int, leg: int) -> None:
        now.update(clock=now["clock"] + 1.0, cpu=now["cpu"] + cores, local=local, leg=leg)
        meter.sample()

    second(0.1, local=0, leg=500)
    second(0.9, local=4000, leg=0)
    second(0.2, local=1000, leg=0)
    assert meter.take() == {
        "busiest_second_cores": 0.9,
        "most_waiting_wireguard_bytes": 4000,
        "most_waiting_leg_bytes": 500,
    }
    second(0.3, local=0, leg=0)
    assert meter.take() == {
        "busiest_second_cores": 0.3,
        "most_waiting_wireguard_bytes": 0,
        "most_waiting_leg_bytes": 0,
    }


def test_a_late_sample_is_a_rate_and_not_a_sum():
    now = cpu = 0.0
    meter = LoadMeter(local=int, leg=int, clock=lambda: now, cpu_clock=lambda: cpu)
    now, cpu = 4.0, 2.0
    meter.sample()
    assert meter.take()["busiest_second_cores"] == 0.5
