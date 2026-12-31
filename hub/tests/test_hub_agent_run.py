"""How long the router's agent has run, once a minute in the hub's log (#944).

A router that starts again loses its own log. The hub's stays, and says at which
second the router fell silent. What it lacked is whether the agent that answers
afterwards is the same one: a number that rose through the gap says yes, one that
began again says no.
"""

from __future__ import annotations

import logging

import pytest

import hub


@pytest.fixture
def clock(monkeypatch):
    """The monotonic clock, turned by hand: clock[0] is now."""
    now = [1000.0]
    monkeypatch.setattr(hub.time, "monotonic", lambda: now[0])
    return now


@pytest.fixture
def registry():
    return hub.Registry([{"name": "router-a", "status_url": "http://192.0.2.1/"}])


@pytest.fixture
def runs(caplog):
    caplog.set_level(logging.INFO, logger="zippie.hub")
    return lambda: [
        r.getMessage()
        for r in caplog.records
        if r.getMessage().startswith("agent_run ")
    ]


def poll(registry, clock, seconds, status):
    for _ in range(round(seconds / hub.POLL_INTERVAL_S)):
        registry.note_router("router-a", status)
        clock[0] += hub.POLL_INTERVAL_S


def test_a_gap_and_a_new_start_can_be_told_from_a_gap_alone(registry, clock, runs):
    poll(registry, clock, 5, {"paths": [], "uptime_s": 5512.4})
    poll(registry, clock, 240, None)
    poll(registry, clock, 5, {"paths": [], "uptime_s": 5757.0})
    poll(registry, clock, 240, None)
    poll(registry, clock, 5, {"paths": [], "uptime_s": 31.9})
    assert runs() == [
        "agent_run router=router-a uptime_s=5512",
        "agent_run router=router-a uptime_s=5757",
        "agent_run router=router-a uptime_s=31",
    ]


def test_one_line_a_minute_also_without_a_leg(registry, clock, runs):
    poll(registry, clock, 600, {"paths": [], "uptime_s": 10.0})
    assert len(runs()) == 10


@pytest.mark.parametrize(
    "value",
    [None, -1, True, "7", [1], float("nan"), float("inf"), 1e300, "1\nagent_run x"],
)
def test_what_is_no_uptime_reads_none(registry, clock, runs, value):
    """Zero would claim a new start."""
    poll(registry, clock, 5, {"paths": [], "uptime_s": value})
    assert runs() == ["agent_run router=router-a uptime_s=none"]


def test_a_report_without_the_field_reads_none(registry, clock, runs):
    poll(registry, clock, 5, {"paths": []})
    assert runs() == ["agent_run router=router-a uptime_s=none"]
