"""One line a minute per leg with its byte counters, in the hub's log (#660).

The open field checks compare two readings of a leg at least a minute apart:
rising counters, a measured round trip, and what the phone says it received.
`leg_change` has no counters and is silent while nothing changes, so only a
reader who could open the page could make that comparison.

As in test_hub_leg_log.py, a status document goes in through
Registry.note_router and log records come out. Only the clock is stubbed.
"""

from __future__ import annotations

import logging

import pytest

import hub

KEYS = [
    "router",
    "leg",
    "state",
    "carrying",
    "rtt_ms",
    "tx_bytes",
    "rx_bytes",
    "listener",
    "from_router",
]


@pytest.fixture
def clock(monkeypatch):
    """The monotonic clock, turned by hand: clock[0] is now."""
    now = [1000.0]
    monkeypatch.setattr(hub.time, "monotonic", lambda: now[0])
    return now


@pytest.fixture
def registry():
    return hub.Registry(
        [
            {"name": "router-a", "status_url": "http://192.0.2.1/"},
            {"name": "router-b", "status_url": "http://192.0.2.2/"},
        ]
    )


@pytest.fixture
def traffic(caplog):
    """The traffic lines so far, each as a dict in the order of its keys."""
    caplog.set_level(logging.INFO, logger="zippie.hub")

    def read() -> list[dict[str, str]]:
        lines = [r.getMessage().split() for r in caplog.records]
        return [
            dict(pair.split("=", 1) for pair in words[1:])
            for words in lines
            if words[0] == "leg_traffic"
        ]

    return read


def phone(name="phone-1", **fields):
    """A phone leg that carries, as a router reports it in packet mode."""
    return {
        "name": name,
        "interface": None,
        "relay_endpoint": "192.0.2.77:51900",
        "dynamic": True,
        "state": "up",
        "rtt_ms": 41.6,
        "effective_weight": 10,
        "in_bond": True,
        "last_error": None,
        "tx_bytes": 0,
        "rx_bytes": 0,
        "link_tx_bytes": 5000,
        "link_rx_bytes": 7000,
        "relay_stats": {
            "listener": "ready",
            "from_router": 12,
            "refused": 0,
            "errors": 0,
        },
        **fields,
    }


def poll(registry, clock, seconds, *paths, router="router-a"):
    """The document holds for `seconds`, polled all the way through."""
    for _ in range(round(seconds / hub.POLL_INTERVAL_S)):
        registry.note_router(router, {"paths": list(paths)})
        clock[0] += hub.POLL_INTERVAL_S


def test_two_readings_a_minute_apart_show_rising_counters(registry, clock, traffic):
    """The comparison the field checks ask for, from the log alone."""
    poll(registry, clock, 60, phone())
    moved = {
        "listener": "ready",
        "from_router": 90,
        "refused": 0,
        "errors": 0,
    }
    poll(
        registry,
        clock,
        5,
        phone(link_tx_bytes=65000, link_rx_bytes=77000, relay_stats=moved),
    )

    first, second = traffic()
    assert list(first) == KEYS
    assert first == {
        "router": "router-a",
        "leg": "phone-1",
        "state": "up",
        "carrying": "1",
        "rtt_ms": "42",
        "tx_bytes": "5000",
        "rx_bytes": "7000",
        "listener": "ready",
        "from_router": "12",
    }
    assert (second["tx_bytes"], second["rx_bytes"]) == ("65000", "77000")
    assert second["from_router"] == "90"


def test_a_leg_that_changes_nothing_is_still_read_once_a_minute(
    registry, clock, traffic
):
    """Not at every poll: ten minutes are 120 polls and ten lines."""
    poll(registry, clock, 600, phone())
    assert len(traffic()) == 10


def test_every_leg_and_every_router_has_its_own_line(registry, clock, traffic):
    down = phone("phone-2", state="down", rtt_ms=None, effective_weight=0)
    poll(registry, clock, 5, phone(), down)
    poll(registry, clock, 5, phone(), router="router-b")
    read = [(line["router"], line["leg"], line["carrying"]) for line in traffic()]
    assert read == [
        ("router-a", "phone-1", "1"),
        ("router-a", "phone-2", "0"),
        ("router-b", "phone-1", "1"),
    ]


def test_a_router_that_does_not_answer_has_no_counters(registry, clock, traffic):
    """Nobody read them, so an old value must not stand there as a new one."""
    poll(registry, clock, 5, phone())
    for _ in range(24):
        registry.note_router("router-a", None)
        clock[0] += hub.POLL_INTERVAL_S
    assert len(traffic()) == 1
    poll(registry, clock, 5, phone())
    assert len(traffic()) == 2


@pytest.mark.parametrize("value", [None, -1, 1.5, True, "7", float("nan"), [1]])
def test_a_counter_that_is_no_count_reads_none(registry, clock, traffic, value):
    """Zero would be a claim that nothing moved."""
    broken = phone(
        tx_bytes=value,
        rx_bytes=value,
        link_tx_bytes=value,
        link_rx_bytes=value,
        relay_stats={"listener": "ready", "from_router": value},
    )
    poll(registry, clock, 5, broken)
    (line,) = traffic()
    assert (line["tx_bytes"], line["rx_bytes"]) == ("none", "none")
    assert (line["listener"], line["from_router"]) == ("ready", "none")


@pytest.mark.parametrize("stats", [None, "ready", [], {}, {"listener": ["ready"]}])
def test_a_leg_without_a_phones_report_says_so(registry, clock, traffic, stats):
    poll(registry, clock, 5, phone(relay_stats=stats))
    (line,) = traffic()
    assert (line["listener"], line["from_router"]) == ("none", "none")


def test_no_address_and_no_free_text_reaches_the_line(registry, clock, traffic, caplog):
    """Only names and words the hub knows: a report cannot write a line."""
    forged = "ready\nleg_traffic router=x"
    poll(
        registry,
        clock,
        5,
        phone(
            "two words\nleg_traffic router=x",
            state=forged,
            last_error="dial 192.0.2.77:51900: refused",
            relay_stats={
                "listener": forged,
                "from_router": 3,
                "last_error": "192.0.2.77",
                "refused_source": "192.0.2.78",
            },
        ),
    )
    (line,) = traffic()
    assert list(line) == KEYS
    assert (line["state"], line["listener"]) == ("unknown", "other")
    said = [r.getMessage() for r in caplog.records if "leg_traffic " in r.getMessage()]
    assert not [text for text in said if "192.0.2" in text or "\n" in text]


def test_a_report_with_too_many_legs_writes_a_bounded_number(registry, clock, traffic):
    poll(registry, clock, 5, *(phone(f"phone-{i}") for i in range(500)))
    assert len(traffic()) == hub.CLIENT_LEG_MAX
