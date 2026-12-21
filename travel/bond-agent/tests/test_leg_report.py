"""A relay says what state its leg is in and why, and the router keeps it.

The vocabulary lives once in docs/leg-report/ and every layer loads the same
fixtures, so a rename fails the router, the hub and both apps together.

Tested from outside: the announce goes through the console over a real socket,
and the report is read back from the control pass seam (`BondAgent.leg_report`),
the published leg row and telemetry.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from zippie import telemetry
from zippie.dynamic import DynamicLegs
from tests.test_console_seam import PHONE_HOST, _agent, _call

FIXTURES = json.loads(
    (Path(__file__).resolve().parents[3] / "docs" / "leg-report" / "fixtures.json").read_text()
)
VALID = [(c["name"], c["report"]) for c in FIXTURES["valid"]]
INVALID = [(c["name"], c["report"]) for c in FIXTURES["invalid"]]


@pytest.fixture
def served(tmp_path):
    agent = _agent(tmp_path)
    agent.start_dashboard()
    yield agent, f"http://127.0.0.1:{agent._http.server_address[1]}"
    agent.stop_dashboard()


def _announce(base, agent, **extra):
    status, body = _call(
        base,
        "POST",
        "/api/legs/announce",
        {"name": "phone", "host": PHONE_HOST, "port": 51999, **extra},
        token=agent.console_token(),
    )
    agent.reconcile_dynamic_legs()
    return status, body


def _row(agent):
    path = next(p for p in agent.paths if p.name == "phone")
    return agent._path_status(path)


@pytest.mark.parametrize("name,report", VALID, ids=[n for n, _ in VALID])
def test_every_valid_report_reaches_the_published_leg_row(served, name, report):
    agent, base = served
    status, _ = _announce(base, agent, leg_report=report)
    assert status == 200
    row = _row(agent)["leg_report"]
    assert {k: row[k] for k in report} == report
    assert row["age_s"] >= 0
    assert set(row) == set(report) | {"age_s"}


@pytest.mark.parametrize("name,report", INVALID, ids=[n for n, _ in INVALID])
def test_an_unknown_report_is_dropped_but_the_lease_is_kept(served, name, report):
    agent, base = served
    status, body = _announce(base, agent, leg_report=report)
    assert status == 200 and body["lease_s"] > 0
    assert "leg_report" not in _row(agent)
    assert agent.leg_report("phone") is None


def test_an_announce_without_a_report_behaves_as_before(served):
    agent, base = served
    assert _announce(base, agent)[0] == 200
    assert "leg_report" not in _row(agent)
    assert agent.leg_report("phone") is None


def test_the_report_follows_only_the_current_lease(served):
    agent, base = served
    carrying = {"v": 1, "state": "carrying"}
    _announce(base, agent, leg_report=carrying)
    assert agent.leg_report("phone")["state"] == "carrying"
    _announce(base, agent)  # an older app renews with no report
    assert agent.leg_report("phone") is None
    _announce(base, agent, leg_report={"v": 1, "state": "paused", "reason": "budget_spent"})
    assert agent.dynamic.withdraw("phone")
    assert agent.leg_report("phone") is None


def test_the_control_pass_reads_state_and_reason_for_the_same_endpoint(served):
    agent, base = served
    _announce(
        base, agent, leg_report={"v": 1, "state": "dropped_upstream", "reason": "dropped_upstream"}
    )
    seen = agent.leg_report("phone")
    assert (seen["state"], seen["reason"]) == ("dropped_upstream", "dropped_upstream")
    # A report belongs to the endpoint that sent it: a stale view of a moved
    # phone must not name the new address's reason.
    assert agent.leg_report("phone", endpoint="10.99.0.77:51999") is None  # leak-guard-allow


def test_the_report_age_counts_from_its_own_receipt():
    now = [100.0]
    legs = DynamicLegs(clock=lambda: now[0])
    legs.announce(
        name="phone",
        host=PHONE_HOST,
        port=51999,
        lease_s=300,
        leg_report={"v": 1, "state": "carrying"},
    )
    assert legs.report_snapshot("phone", f"{PHONE_HOST}:51999")["age_s"] == 0
    now[0] += 42.4
    snap = legs.report_snapshot("phone", f"{PHONE_HOST}:51999")
    assert snap == {"v": 1, "state": "carrying", "age_s": 42.4}


def test_telemetry_counts_legs_by_state_and_reason():
    paths = [
        {"name": "a", "leg_report": {"v": 1, "state": "carrying", "age_s": 1.0}},
        {"name": "b", "leg_report": {"v": 1, "state": "carrying", "age_s": 2.0}},
        {
            "name": "c",
            "leg_report": {"v": 1, "state": "paused", "reason": "budget_spent", "age_s": 1.0},
        },
        {"name": "d"},
    ]
    samples = telemetry._samples({"mode": "aggregate", "paths": paths})
    counts = {tuple(tags): v for n, v, tags in samples if n == "relay_legs"}
    assert counts[("mode:aggregate", "relay_state:carrying", "relay_reason:none")] == 2
    assert counts[("mode:aggregate", "relay_state:paused", "relay_reason:budget_spent")] == 1
    assert len(counts) == 2
