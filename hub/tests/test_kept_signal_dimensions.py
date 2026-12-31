"""The three kept signals carry no tag of a connection, a packet, a client
or an endpoint (#407).

The kept set is small on purpose: per-link health, failover read from it,
and the hub's own pulse (the table in docs/state-of-play.md). The hub's log
carries the three signals in five line kinds - leg_baseline, leg_change,
leg_flapping, leg_settled and router_health. The dimension rule covers all
of them: only the router and a bounded leg name, never a connection, packet,
client or endpoint. A per-connection tag in a log line is unbounded cost and
a privacy leak at once, and it would arrive quietly: a new key on one line is
invisible in review.

So this file pins the rule at the seam where the hub writes its log. Status
documents go in carrying every high-cardinality field the router could ever
add - relay endpoints, byte counters, raw error text, addresses at document
level - and the five line kinds come out. The assertion is over what the
lines carry: their exact key vocabulary, value shapes, and the absence of
every hostile field the document offered. Three signals, five line kinds;
both counts are named where they are used.

`leg_traffic` (#660) is no kept signal. It carries byte counters as values,
which is its purpose, and test_hub_leg_traffic.py holds it to the same rule for
names: the router and a bounded leg name, never an address or free text.
"""

from __future__ import annotations

import logging
import re

import pytest

import hub

# Every high-cardinality field a status document could offer, on the leg row
# and at document level. None of it may reach a kept line.
HOSTILE_ROW = {
    "relay_endpoint": "192.0.2.77:51900",
    "rx_bytes": 987654321,
    "tx_bytes": 123456789,
    "last_error": "dial 192.0.2.77:51900: connection refused",
}
HOSTILE_DOC = {"wan_address": "192.0.2.77", "sessions": 42}
FORBIDDEN = ("192.0.2.77", "51900", "987654321", "123456789", "refused")

# The exact key vocabulary of each line kind that carries a kept signal.
# A key outside these sets is a regression, whatever its name.
KEYS = {
    "leg_baseline": {
        "router",
        "leg",
        "state",
        "carrying",
        "in_bond",
        "rtt_ms",
        "reason",
    },
    "leg_change": {
        "router",
        "leg",
        "from",
        "to",
        "carrying",
        "in_bond",
        "rtt_ms",
        "held_s",
        "reason",
    },
    "leg_flapping": {"router", "leg", "changes", "window_s"},
    "leg_settled": {
        "router",
        "leg",
        "state",
        "carrying",
        "in_bond",
        "rtt_ms",
        "held_s",
        "changes",
        "reason",
    },
    "router_health": {
        "router",
        "reachable",
        "answering",
        "carrying_legs",
        "config_error",
        "bond",
    },
}
COUNT_KEYS = {"carrying", "in_bond", "held_s", "changes", "window_s"}
FLAG_KEYS = {"reachable", "answering", "config_error"}
WORD_KEYS = {"state", "from", "to", "reason", "bond"}


class Clock:
    """The monotonic clock, turned by hand."""

    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


@pytest.fixture
def clock(monkeypatch):
    clock = Clock()
    monkeypatch.setattr(hub.time, "monotonic", clock)
    return clock


@pytest.fixture
def kept_lines(caplog):
    """Every kept line logged so far, in order."""
    caplog.set_level(logging.INFO, logger="zippie.hub")

    def lines() -> list[str]:
        return [
            record.getMessage()
            for record in caplog.records
            if record.getMessage().split(" ", 1)[0] in KEYS
        ]

    return lines


@pytest.fixture
def feed(clock):
    """Give the hub one status document per poll interval, as the poller does."""
    reg = hub.Registry([{"name": "router-a", "status_url": "http://192.0.2.1/"}])

    def send(*paths, seconds=hub.POLL_INTERVAL_S, **document):
        polls = max(1, round(seconds / hub.POLL_INTERVAL_S))
        for _ in range(polls):
            reg.note_router("router-a", {"paths": list(paths), **document})
            clock.now += hub.POLL_INTERVAL_S

    send.registry = reg
    return send


def phone(**fields):
    """A phone leg carrying normally, carrying every hostile field."""
    return {
        "name": "phone-1",
        "interface": None,
        "relay_endpoint": HOSTILE_ROW["relay_endpoint"],
        "dynamic": True,
        "state": "up",
        "rtt_ms": 41.6,
        "effective_weight": 10,
        "in_bond": True,
        "last_error": HOSTILE_ROW["last_error"],
        "rx_bytes": HOSTILE_ROW["rx_bytes"],
        "tx_bytes": HOSTILE_ROW["tx_bytes"],
        **fields,
    }


def wire(**fields):
    return {"name": "wire", "interface": "eth0", "dynamic": False, **fields}


DOWN = {"state": "down", "rtt_ms": None, "effective_weight": 0, "in_bond": False}


def check_line(line: str) -> None:
    """One kept line: exact keys, sane values, nothing hostile anywhere."""
    tokens = line.split()
    event, pairs = tokens[0], tokens[1:]
    keys: dict[str, str] = {}
    for pair in pairs:
        key, sep, value = pair.partition("=")
        assert sep, f"token {pair!r} carries no key=value in: {line}"
        assert key not in keys, f"repeated key {key} in: {line}"
        keys[key] = value
    assert keys.keys() == KEYS[event], (
        f"{event}: keys {sorted(keys)} != {sorted(KEYS[event])} in: {line}"
    )
    for key, value in keys.items():
        if key in COUNT_KEYS:
            assert value.isdigit(), f"{event} {key}={value} not a count: {line}"
        elif key in FLAG_KEYS:
            assert value in ("0", "1"), f"{event} {key}={value} not a flag: {line}"
        elif key == "rtt_ms":
            assert value.isdigit() or value == "none", (
                f"{event} rtt_ms={value} not a count or none: {line}"
            )
        elif key == "carrying_legs":
            assert value.isdigit() or value == "unknown", (
                f"router_health carrying_legs={value}: {line}"
            )
        elif key in WORD_KEYS:
            assert re.fullmatch(r"[a-z_]+", value), (
                f"{event} {key}={value} not one word: {line}"
            )
        else:  # router, leg: the only free strings, and the line is their bound
            assert value != "", f"empty {key}: {line}"
    for needle in FORBIDDEN:
        assert needle not in line, f"{needle} reached a kept line: {line}"


def test_all_five_kept_lines_against_a_hostile_document(clock, feed, kept_lines):
    """One run drives all five kept lines out of documents full of tags."""
    sink = hub.PathHealthLog()
    sink.observe_router("router-a", None, reachable=False, home_receiving=False)
    feed(wire(), phone(**HOSTILE_DOC))
    feed(wire(), phone(**HOSTILE_DOC, **DOWN))
    for flip in range(11):
        state = DOWN if flip % 2 == 0 else {}
        feed(wire(), phone(**HOSTILE_DOC, **state))
    for _ in range(90):
        feed(wire(), phone(**HOSTILE_DOC, **DOWN))

    seen = {line.split(" ", 1)[0] for line in kept_lines()}
    assert seen == set(KEYS), f"kept lines missing: {sorted(set(KEYS) - seen)}"
    for line in kept_lines():
        check_line(line)


def test_the_vocabulary_pin_holds_without_hostile_fields(clock, feed, kept_lines):
    """The exact key pin does not lean on the hostile fields being offered."""
    feed(wire())
    feed(wire(), phone(**DOWN))
    assert kept_lines(), "no kept lines at all"
    for line in kept_lines():
        check_line(line)


def test_the_router_health_line_against_a_made_up_document(clock, kept_lines):
    """Document-level address fields never reach the line's keys or values."""
    sink = hub.PathHealthLog()
    sink.observe_router(
        "router-a",
        {"paths": [phone(**HOSTILE_ROW)], **HOSTILE_DOC},
        reachable=True,
    )
    (line,) = [m for m in kept_lines() if m.startswith("router_health ")]
    check_line(line)
    keys = dict(pair.partition("=")[::2] for pair in line.split()[1:])
    assert keys["router"] == "router-a"
    assert keys["carrying_legs"] == "1"  # the document carries one leg with weight
    assert (
        keys["bond"] == "carrying"
    )  # the verdict word for an answered, carrying document
