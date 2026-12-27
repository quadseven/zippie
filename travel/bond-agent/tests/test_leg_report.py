"""A relay says what state its leg is in and why, and the router keeps it.

The vocabulary lives once in docs/leg-report/ and every layer loads the same
fixtures, so a rename fails the router, the hub and both apps together.

Tested from outside: the announce goes through the console over a real socket,
and the report is read back from the control pass seam (`BondAgent.leg_report`),
the published leg row and telemetry.
"""

from __future__ import annotations

import json
import threading
from pathlib import Path

import pytest

from zippie import dynamic, telemetry
from zippie.dynamic import MAX_WITHDRAWN_REPORTS, DynamicLegs
from tests.test_console_seam import PHONE_HOST, _agent, _call

SHARED = Path(__file__).resolve().parents[3] / "docs" / "leg-report"
FIXTURES = json.loads((SHARED / "fixtures.json").read_text())
SCHEMA = json.loads((SHARED / "schema.json").read_text())
VALID = [(c["name"], c["report"]) for c in FIXTURES["valid"]]
INVALID = [(c["name"], c["report"]) for c in FIXTURES["invalid"]]
STOPPED = [(c["name"], c["report"]) for c in FIXTURES["stopped"]]
WITHDRAW = [pytest.param(c["body"], c["published"], id=c["name"]) for c in FIXTURES["withdraw"]]
HELD = {"v": 1, "state": "cellular_not_ready", "reason": "cellular_unusable"}
# Written out and not imported, so that the router cannot move them unnoticed.
# The lease is the one in docs/phone-setup.md, the day is the one in #691.
LEASE_S = 45.0
DAY_S = 86400.0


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


def test_the_router_vocabulary_is_the_shared_schema():
    assert dynamic.LEG_REPORT_VERSION == SCHEMA["version"]
    assert set(dynamic.LEG_REPORT_STATES) == set(SCHEMA["properties"]["state"]["enum"])
    assert set(dynamic.LEG_REPORT_REASONS) == set(SCHEMA["properties"]["reason"]["enum"])


def test_the_fixtures_name_every_state_of_the_schema():
    named = {report["state"] for _, report in VALID + STOPPED}
    assert named == set(SCHEMA["properties"]["state"]["enum"])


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


# ------------------------------------------------ a phone that is held (#603)
# It cannot carry, so it does not announce. It withdraws on every pass instead,
# and the withdraw says why. That must be visible and must never make it a leg.
def _withdraw(base, agent, body):
    return _call(base, "POST", "/api/legs/withdraw", body, token=agent.console_token())


def _published(agent):
    return {w["name"]: w["leg_report"] for w in agent.status_dict()["withdrawn_legs"]}


@pytest.mark.parametrize("body,published", WITHDRAW)
def test_a_phone_that_never_announced_is_explained_and_is_not_a_leg(served, body, published):
    agent, base = served
    before = [p.name for p in agent.paths]
    status, answer = _withdraw(base, agent, body)
    assert (status, answer) == (200, {"leg": "phone", "withdrawn": False})

    agent.reconcile_dynamic_legs()
    seen = _published(agent)
    if published is None:
        assert seen == {}
    else:
        assert seen["phone"].pop("age_s") >= 0
        assert seen == {"phone": published}
    # No lease, no path, and so nothing a route or a link could be built from.
    assert [p.name for p in agent.paths] == before
    assert agent.dynamic.live() == [] and agent.dynamic.remaining("phone") is None
    assert "phone" not in agent._transport_ids


def test_a_report_on_a_withdraw_never_keeps_the_leg(served):
    agent, base = served
    _announce(base, agent)
    status, answer = _withdraw(base, agent, {"name": "phone", "leg_report": HELD})
    assert (status, answer["withdrawn"]) == (200, True)
    assert agent.dynamic.live() == []
    agent.reconcile_dynamic_legs()
    assert all(p.name != "phone" for p in agent.paths)
    assert _published(agent)["phone"]["state"] == "cellular_not_ready"


def test_announcing_again_clears_the_held_report(served):
    agent, base = served
    _withdraw(base, agent, {"name": "phone", "leg_report": HELD})
    assert "phone" in _published(agent)
    _announce(base, agent)
    assert _published(agent) == {}
    assert "leg_report" not in _row(agent)


def test_a_path_the_router_already_has_is_not_listed_as_withdrawn(served):
    agent, base = served
    static = agent.paths[0].name
    _withdraw(base, agent, {"name": static, "leg_report": HELD})
    assert _published(agent) == {}
    assert agent.paths[0].name == static


def test_a_held_report_lasts_one_lease_from_its_own_arrival():
    now = [0.0]
    legs = DynamicLegs(clock=lambda: now[0])
    assert legs.withdraw("phone", leg_report=HELD) is False
    now[0] = 30.0
    later = {**HELD, "reason": "cellular_lost"}
    legs.withdraw("phone", leg_report=later)
    now[0] = 30.0 + LEASE_S - 1
    assert legs.withdrawn_reports() == {"phone": {**later, "age_s": LEASE_S - 1}}
    now[0] += 1
    assert legs.withdrawn_reports() == {}


def test_held_reports_are_capped_and_need_a_leg_name():
    legs = DynamicLegs(clock=lambda: 0.0)
    for i in range(MAX_WITHDRAWN_REPORTS + 1):
        legs.withdraw(f"phone-{i}", leg_report=HELD)
    legs.withdraw("Not A Leg Name", leg_report=HELD)
    kept = legs.withdrawn_reports()
    assert len(kept) == MAX_WITHDRAWN_REPORTS
    assert "phone-0" not in kept and f"phone-{MAX_WITHDRAWN_REPORTS}" in kept


def test_a_held_phone_is_logged_once_not_every_pass(served, caplog):
    agent, base = served
    with caplog.at_level("INFO"):
        for _ in range(3):
            _withdraw(base, agent, {"name": "phone", "leg_report": HELD})
    lines = [r for r in caplog.records if "leg withdrawn" in r.getMessage()]
    assert len(lines) == 1
    assert "cellular_not_ready" in lines[0].getMessage()


# ------------------------------------------- a relay that has stopped (#691)
# It says why once, on its goodbye, and then nothing more.
@pytest.mark.parametrize("name,report", STOPPED, ids=[n for n, _ in STOPPED])
def test_a_goodbye_says_why_the_relay_stopped_and_leaves_no_leg(served, name, report):
    agent, base = served
    _announce(base, agent)
    status, answer = _withdraw(base, agent, {"name": "phone", "leg_report": report})
    assert (status, answer["withdrawn"]) == (200, True)
    agent.reconcile_dynamic_legs()
    seen = _published(agent)["phone"]
    assert seen.pop("age_s") >= 0
    assert seen == report
    assert agent.dynamic.live() == []
    assert all(p.name != "phone" for p in agent.paths)
    assert "phone" not in agent._transport_ids


@pytest.mark.parametrize("name,report", STOPPED, ids=[n for n, _ in STOPPED])
def test_a_phone_that_announces_cannot_say_it_has_stopped(served, name, report):
    agent, base = served
    assert _announce(base, agent, leg_report=report)[0] == 200
    assert "leg_report" not in _row(agent)


@pytest.mark.parametrize("name,report", INVALID, ids=[n for n, _ in INVALID])
def test_an_unusable_goodbye_report_is_dropped(served, name, report):
    agent, base = served
    status, _ = _withdraw(base, agent, {"name": "phone", "leg_report": report})
    assert status == 200 and _published(agent) == {}


def test_a_stop_is_kept_until_the_phone_announces_and_at_most_a_day():
    now = [0.0]
    legs = DynamicLegs(clock=lambda: now[0])
    stopped = dict(STOPPED[0][1])
    legs.withdraw("phone", leg_report=stopped)
    now[0] = DAY_S - 1
    assert legs.withdrawn_reports() == {"phone": {**stopped, "age_s": DAY_S - 1}}
    now[0] += 1
    assert legs.withdrawn_reports() == {}

    legs.withdraw("phone", leg_report=stopped)
    legs.announce(name="phone", host=PHONE_HOST, port=51999)
    assert legs.withdrawn_reports() == {}


def test_a_bare_goodbye_does_not_erase_the_reason():
    legs = DynamicLegs(clock=lambda: 0.0)
    stopped = dict(STOPPED[0][1])
    legs.withdraw("phone", leg_report=stopped)
    legs.withdraw("phone")
    assert legs.withdrawn_reports()["phone"]["reason"] == stopped["reason"]


def test_a_newer_reason_without_a_report_ends_the_older_report():
    legs = DynamicLegs(clock=lambda: 0.0)
    legs.withdraw("phone", leg_report=dict(STOPPED[0][1]))
    legs.withdraw("phone", "cellular_unbound")
    assert legs.withdrawn_reports() == {}
    assert legs.withdrawn() == [("phone", "cellular_unbound")]


def test_a_held_phone_that_repeats_only_its_report_keeps_the_reason_it_gave():
    legs = DynamicLegs(clock=lambda: 0.0)
    legs.withdraw("phone", "cellular_unbound", leg_report=HELD)
    legs.withdraw("phone", leg_report=HELD)
    assert legs.withdrawn() == [("phone", "cellular_unbound")]
    assert legs.withdrawn_reports() == {"phone": {**HELD, "age_s": 0.0}}


def test_expired_reports_do_not_push_out_a_stop_that_still_counts():
    now = [0.0]
    legs = DynamicLegs(clock=lambda: now[0])
    legs.withdraw("stopped-phone", leg_report=dict(STOPPED[0][1]))
    for i in range(MAX_WITHDRAWN_REPORTS - 1):
        legs.withdraw(f"held-{i}", leg_report=HELD)
    now[0] = LEASE_S
    legs.withdraw("new-phone", leg_report=HELD)
    assert set(legs.withdrawn_reports()) == {"stopped-phone", "new-phone"}


def test_a_phone_that_returns_while_the_status_is_read_keeps_no_half_goodbye(tmp_path, monkeypatch):
    agent = _agent(tmp_path)
    agent.dynamic.withdraw("phone", "user_stop", leg_report=dict(STOPPED[0][1]))
    load = agent._leg_store.load

    def announces_meanwhile():
        agent.dynamic.announce(name="phone", host=PHONE_HOST, port=51999)
        return load()

    monkeypatch.setattr(agent._leg_store, "load", announces_meanwhile)
    [entry] = agent.status_dict()["withdrawn_legs"]
    assert entry["reason"] == "user_stop"
    assert entry["leg_report"]["state"] == "stopped"


def test_the_status_waits_for_an_announce_without_the_bond_lock(tmp_path, monkeypatch):
    """An announce reads the neighbour table while it holds the lease store."""
    agent = _agent(tmp_path)
    agent.paths.clear()
    entered, release = threading.Event(), threading.Event()

    def slow_table(_host):
        entered.set()
        assert release.wait(5)

    monkeypatch.setattr(dynamic, "lan_neighbor", slow_table)
    announce = threading.Thread(
        target=lambda: agent.dynamic.announce(name="phone", host=PHONE_HOST, port=51999)
    )
    announce.start()
    assert entered.wait(5)
    status = threading.Thread(target=agent._capture_status_memory)
    status.start()
    status.join(0.2)
    waiting = status.is_alive()
    free = agent._lock.acquire(timeout=0.2)
    if free:
        agent._lock.release()
    release.set()
    announce.join(5)
    status.join(5)
    assert waiting
    assert free


def test_telemetry_counts_a_held_phone_too():
    held = [{"name": "phone", "leg_report": {**HELD, "age_s": 1.0}}]
    samples = telemetry._samples({"mode": "aggregate", "paths": [], "withdrawn_legs": held})
    tags = ["mode:aggregate", "relay_state:cellular_not_ready", "relay_reason:cellular_unusable"]
    assert ("relay_legs", 1, tags) in samples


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


def test_a_short_reason_and_a_report_from_one_phone_stand_in_one_entry() -> None:
    """The withdraw carries both words (#651 and #686); the hub reads one row per phone."""
    from zippie.status_doc import _withdrawn_entries

    report = {"v": 1, "state": "cellular_not_ready", "reason": "cellular_unusable", "age_s": 3.0}
    assert _withdrawn_entries(
        (("phone", "cellular_unbound"), ("tablet", "user_stop")),
        (("phone", report), ("spare", report)),
    ) == [
        {"name": "phone", "reason": "cellular_unbound", "leg_report": report},
        {"name": "tablet", "reason": "user_stop"},
        {"name": "spare", "leg_report": report},
    ]
