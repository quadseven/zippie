"""The hub shows what a relay says about its own leg, next to the router's verdict.

The vocabulary is read from docs/leg-report/, the same files the router and both
apps test against, so a rename breaks this file too.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

import hub

SHARED = Path(__file__).resolve().parents[2] / "docs" / "leg-report"
SCHEMA = json.loads((SHARED / "schema.json").read_text())
FIXTURES = json.loads((SHARED / "fixtures.json").read_text())
VALID = [(c["name"], c["report"]) for c in FIXTURES["valid"]]
STOPPED = [(c["name"], c["report"]) for c in FIXTURES["stopped"]]
INVALID = [(c["name"], c["report"]) for c in FIXTURES["invalid"]]


def _leg(name="phone", **extra):
    return {
        "name": name,
        "interface": "br-lan",
        "rtt_ms": None,
        "in_bond": True,
        "contributing": False,
        "link_rx_bytes": 0,
        "state": "degraded",
        **extra,
    }


def _verdict(leg, declared=("phone",)):
    legs = hub.bond_legs({"declared_relays": list(declared), "paths": [leg]})
    return next(p for p in legs if p["name"] == "phone")


def test_the_hub_vocabulary_is_the_shared_schema():
    assert hub.LEG_REPORT_VERSION == SCHEMA["version"]
    assert set(hub.LEG_REPORT_STATES) == set(SCHEMA["properties"]["state"]["enum"])
    assert set(hub.LEG_REPORT_REASONS) == set(SCHEMA["properties"]["reason"]["enum"])


def test_the_schema_itself_forbids_a_reason_on_a_leg_with_no_fault():
    quiet = SCHEMA["if"]["properties"]["state"]["enum"]
    assert SCHEMA["then"] == {"not": {"required": ["reason"]}}
    for state in SCHEMA["properties"]["state"]["enum"]:
        report = {"v": 1, "state": state, "reason": "other", "age_s": 1.0}
        shown = "leg_report" in hub.bond_legs({"paths": [_leg(leg_report=report)]})[0]
        assert shown is (state not in quiet), state


@pytest.mark.parametrize(
    "extra", [{}, *({"leg_report": dict(r, age_s=3.0)} for _, r in VALID)]
)
def test_an_ordinary_leg_passes_the_report_check_unchanged(extra):
    leg = _leg(label="Phone | b", note="carrying", **extra)
    assert hub._with_clean_report(dict(leg)) == leg


def test_a_bad_report_costs_the_leg_only_its_report():
    leg = _leg(label="Phone | b")
    assert hub._with_clean_report({**leg, "leg_report": {"v": 9}}) == leg


@pytest.mark.parametrize("name,report", VALID, ids=[n for n, _ in VALID])
def test_a_valid_report_reaches_the_leg_row(name, report):
    sent = dict(report, age_s=3.0)
    assert hub.bond_legs({"paths": [_leg(leg_report=sent)]})[0]["leg_report"] == sent


@pytest.mark.parametrize("name,report", INVALID, ids=[n for n, _ in INVALID])
def test_an_invalid_report_never_reaches_the_page(name, report):
    leg = _leg(
        leg_report=dict(report, age_s=1.0) if isinstance(report, dict) else report
    )
    assert "leg_report" not in hub.bond_legs({"paths": [leg]})[0]


@pytest.mark.parametrize("age", [-1, True, "3", None, float("nan"), float("inf")])
def test_a_report_with_no_usable_age_is_dropped(age):
    leg = _leg(leg_report={"v": 1, "state": "carrying", "age_s": age})
    assert "leg_report" not in hub.bond_legs({"paths": [leg]})[0]


@pytest.mark.parametrize(
    "state,reason",
    [
        ("cellular_not_ready", "cellular_unusable"),
        ("dropped_upstream", "dropped_upstream"),
        ("listener_not_ready", "listener_failed"),
        ("paused", "budget_spent"),
    ],
)
def test_a_fresh_report_names_the_fault_when_the_router_measured_no_reply(
    state, reason
):
    report = {"v": 1, "state": state, "age_s": 5.0}
    if reason:
        report["reason"] = reason
    row = _verdict(_leg(leg_report=report))
    assert row["relay_state"] == state
    assert row["state"] == "down" and row["in_bond"] is False


def test_silent_is_kept_only_for_a_leg_with_no_report():
    assert (
        _verdict(_leg(), declared=["phone", "ghost"])["relay_state"] == "heartbeat_only"
    )
    legs = hub.bond_legs({"declared_relays": ["ghost"], "paths": []})
    assert legs[0]["relay_state"] == "silent"


def test_a_stale_report_does_not_override_the_router():
    report = {
        "v": 1,
        "state": "cellular_not_ready",
        "reason": "cellular_lost",
        "age_s": hub.LEG_REPORT_FRESH_S + 1,
    }
    row = _verdict(_leg(leg_report=report))
    assert row["relay_state"] == "heartbeat_only"
    # It stays on the row: the page still shows its state, reason and age.
    assert row["leg_report"] == report


def test_a_stale_report_of_an_absent_phone_stays_beside_the_word_silent():
    old = _held(HELD, age_s=hub.LEG_REPORT_FRESH_S + 1)
    leg = _phone(
        _hub({"paths": [], "declared_relays": ["phone"], "withdrawn_legs": old})
    )
    assert leg["missing"] is True and leg["relay_state"] == "silent"
    assert leg["leg_report"] == old[0]["leg_report"]


def test_a_measured_reply_outranks_the_relays_own_account():
    report = {"v": 1, "state": "cellular_not_ready", "age_s": 1.0}
    row = _verdict(
        _leg(rtt_ms=21, contributing=True, link_rx_bytes=9, leg_report=report)
    )
    assert row["relay_state"] == "carrying"


def test_a_relay_saying_it_carries_does_not_hide_a_silent_heartbeat():
    report = {"v": 1, "state": "carrying", "age_s": 1.0}
    assert _verdict(_leg(leg_report=report))["relay_state"] == "heartbeat_only"


def test_a_held_bond_stays_bypassed_whatever_the_relay_says():
    report = {"v": 1, "state": "dropped_upstream", "age_s": 1.0}
    status = {
        "declared_relays": ["phone"],
        "bond_standdown": True,
        "paths": [_leg(leg_report=report)],
    }
    assert hub.bond_legs(status)[0]["relay_state"] == "bypassed"


# ------------------------------------------------ a phone that is held (#603)
WITHDRAWN = [
    pytest.param(c["published"], id=c["name"])
    for c in FIXTURES["withdraw"]
    if c["published"] is not None
]
HELD = {"v": 1, "state": "cellular_not_ready", "reason": "cellular_unusable"}


def _hub(status, **config):
    registry = hub.Registry([{"name": "r", **config}])
    registry.note_router("r", status)
    return registry


def _phone(registry):
    (node,) = registry.snapshot()
    return next((p for p in node["legs"] if p["name"] == "phone"), None)


def _held(report, age_s=4.0, name="phone"):
    return [{"name": name, "leg_report": {**report, "age_s": age_s}}]


@pytest.mark.parametrize("published", WITHDRAWN)
@pytest.mark.parametrize("declared", [[], ["phone"]], ids=["undeclared", "declared"])
def test_a_phone_that_only_ever_withdrew_shows_its_reason(published, declared):
    status = {
        "paths": [],
        "declared_relays": declared,
        "withdrawn_legs": _held(published),
    }
    leg = _phone(_hub(status))
    assert leg["relay_state"] == "cellular_not_ready"
    assert leg["leg_report"] == {**published, "age_s": 4.0}
    # Explained, and still down: it is no part of the bond.
    assert leg["missing"] is True and leg["state"] == "down"
    assert leg["in_bond"] is False and leg["effective_weight"] == 0
    assert not leg.get("last_error")


def test_a_held_phone_is_not_counted_as_a_leg():
    status = {"paths": [], "withdrawn_legs": _held(HELD)}
    assert hub.bond_legs(status) == []
    assert hub.router_health("r", status, True)["carrying_legs"] == 0


@pytest.mark.parametrize(
    "rows",
    [
        None,
        "phone",
        [None, 3],
        _held({"v": 1, "state": "on fire"}),
        _held(HELD, age_s=hub.LEG_REPORT_FRESH_S + 1),
        _held({"v": 1, "state": "carrying"}),
        _held(HELD, name="other"),
    ],
)
def test_silent_stays_for_a_declared_phone_with_no_usable_report(rows):
    status = {"paths": [], "declared_relays": ["phone"], "withdrawn_legs": rows}
    assert _phone(_hub(status))["relay_state"] == "silent"


def test_a_phone_seen_before_is_explained_while_it_is_held():
    registry = _hub({"paths": [_leg(label="Phone", relay_endpoint="192.0.2.8:51999")]})
    registry.note_router("r", {"paths": [], "withdrawn_legs": _held(HELD)})
    leg = _phone(registry)
    assert (leg["label"], leg["relay_state"]) == ("Phone", "cellular_not_ready")
    assert leg["lastSeen"] is not None

    # The report lapses on the router: the row goes back to plain absence.
    registry.note_router("r", {"paths": []})
    leg = _phone(registry)
    assert "leg_report" not in leg and leg["last_error"] == "absent from report"


def test_an_unreachable_router_vouches_for_no_held_phone():
    registry = _hub({"paths": [], "withdrawn_legs": _held(HELD)})
    registry.note_router("r", None)
    assert "leg_report" not in _phone(registry)


# ------------------------------------------- a relay that has stopped (#691)
STOP = {"v": 1, "state": "stopped", "reason": "other_vpn_active"}


@pytest.mark.parametrize("name,report", STOPPED, ids=[n for n, _ in STOPPED])
@pytest.mark.parametrize("age_s", [2.0, 3 * 3600.0])
def test_a_stopped_relay_says_why_hours_later_and_is_not_a_leg(name, report, age_s):
    status = {"paths": [], "withdrawn_legs": _held(report, age_s=age_s)}
    leg = _phone(_hub(status))
    assert leg["relay_state"] == "stopped"
    assert leg["leg_report"] == {**report, "age_s": age_s}
    assert leg["missing"] is True and leg["in_bond"] is False
    assert not leg.get("last_error")
    assert hub.router_health("r", status, True)["carrying_legs"] == 0


def test_a_stop_older_than_a_day_no_longer_explains_the_row():
    old = _held(STOP, age_s=86401.0)
    leg = _phone(_hub({"paths": [], "withdrawn_legs": old}))
    assert leg.get("relay_state") != "stopped"


def _idle(age_s=40.0, name="phone"):
    return [{"name": name, "age_s": age_s}]


@pytest.mark.parametrize("declared", [[], ["phone"]], ids=["undeclared", "declared"])
def test_a_phone_the_router_sees_with_no_relay_is_named_so(declared):
    status = {"paths": [], "declared_relays": declared, "idle_phones": _idle()}
    leg = _phone(_hub(status))
    assert leg["relay_state"] == "on_wifi_relay_stopped"
    assert leg["idle_on_wifi_s"] == 40.0
    assert leg["missing"] is True and leg["in_bond"] is False
    assert hub.router_health("r", status, True)["carrying_legs"] == 0


def test_where_the_phone_is_comes_first_and_its_reason_stays():
    status = {
        "paths": [],
        "withdrawn_legs": _held(STOP, age_s=7200.0),
        "idle_phones": _idle(),
    }
    leg = _phone(_hub(status))
    assert leg["relay_state"] == "on_wifi_relay_stopped"
    assert leg["leg_report"]["reason"] == "other_vpn_active"


@pytest.mark.parametrize(
    "rows",
    [
        None,
        "phone",
        [None, 3, {"name": "phone"}],
        _idle(age_s=True),
        _idle(age_s=-1),
        _idle(age_s=float("inf")),
        _idle(name="other"),
    ],
)
def test_a_malformed_finding_changes_nothing(rows):
    status = {"paths": [], "declared_relays": ["phone"], "idle_phones": rows}
    assert _phone(_hub(status))["relay_state"] == "silent"


def test_a_phone_with_a_leg_is_never_called_idle():
    leg = _leg(rtt_ms=20, contributing=True, relay_endpoint="192.0.2.8:51999")
    status = {"declared_relays": ["phone"], "paths": [leg], "idle_phones": _idle()}
    row = _phone(_hub(status))
    assert row["relay_state"] == "carrying" and "idle_on_wifi_s" not in row


def test_a_held_bond_stays_bypassed_for_an_idle_phone_too():
    status = {
        "paths": [],
        "declared_relays": ["phone"],
        "bond_standdown": True,
        "idle_phones": _idle(),
    }
    assert _phone(_hub(status))["relay_state"] == "bypassed"


def test_an_idle_phone_without_a_report_keeps_the_short_reason_of_its_goodbye():
    """An app that sends only the short withdraw reason (#651) still says why."""
    status = {
        "paths": [],
        "declared_relays": ["phone"],
        "withdrawn_legs": [{"name": "phone", "reason": "user_stop"}],
        "idle_phones": _idle(),
    }
    leg = _phone(_hub(status))
    assert leg["relay_state"] == "on_wifi_relay_stopped"
    assert leg["last_error"] == "user_stop"


def test_an_idle_phone_that_never_said_why_has_no_guessed_reason():
    leg = _phone(
        _hub({"paths": [], "declared_relays": ["phone"], "idle_phones": _idle()})
    )
    assert leg["last_error"] is None


@pytest.mark.parametrize(
    ("rows", "count"),
    [
        ([{"name": "ghost", "age_s": -1}], 0),
        ([{"name": f"phone-{i}", "age_s": 5.0} for i in range(70)], 64),
    ],
    ids=["unusable age", "too many"],
)
def test_the_history_keeps_only_findings_that_the_page_would_show(rows, count):
    registry = hub.Registry([{"name": "r"}])
    registry.note_router("r", {"paths": [], "idle_phones": rows})
    [node] = registry.snapshot()
    assert len(node["legs"]) == count
