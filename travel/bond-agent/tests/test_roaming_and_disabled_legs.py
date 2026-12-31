"""A leg nobody may use is not used, also when it is the last one left.

Two ways to say so: the phone says it roams, and the operator sets `enabled` to
false in the console. Before this, `enabled: false` took the weight and kept the
socket and its keepalives, and the gate that never starves the bond could still
hand such a leg the traffic.
"""

from __future__ import annotations

import pytest

from tests.test_console_seam import PHONE_HOST, _agent, _call
from tests.test_quick_takeover import _bond
from zippie import policy
from zippie.models import PathState

ROAMING = {"v": 1, "state": "paused", "reason": "roaming"}


@pytest.fixture
def served(tmp_path):
    agent = _agent(tmp_path)
    agent.start_dashboard()
    yield agent, f"http://127.0.0.1:{agent._http.server_address[1]}"
    agent.stop_dashboard()


def _announce(served, **extra):
    agent, base = served
    status, body = _call(
        base,
        "POST",
        "/api/legs/announce",
        {"name": "phone", "host": PHONE_HOST, "port": 51999, **extra},
        token=agent.console_token(),
    )
    agent.reconcile_dynamic_legs()
    return status, body


def _names(agent):
    return [p.name for p in agent.paths]


def test_a_phone_that_says_it_roams_gets_no_lease(served):
    status, _ = _announce(served, roaming=True)
    assert status == 409
    assert "phone" not in _names(served[0])


def test_a_leg_that_starts_to_roam_leaves_at_once_and_says_why(served):
    agent, _ = served
    assert _announce(served, roaming=False)[0] == 200
    assert "phone" in _names(agent)
    assert _announce(served, roaming=True)[0] == 409
    assert "phone" not in _names(agent)
    kept = agent.dynamic.withdrawn_reports()["phone"]
    assert {k: kept[k] for k in ROAMING} == ROAMING
    assert agent.dynamic.withdrawn() == [("phone", "roaming")]


def test_a_leg_that_stops_roaming_comes_back(served):
    _announce(served, roaming=True)
    assert _announce(served, roaming=False)[0] == 200
    assert "phone" in _names(served[0])
    assert served[0].dynamic.withdrawn_reports() == {}


def test_the_owner_can_allow_it_on_the_phone(served):
    assert _announce(served, roaming=True, roaming_allowed=True)[0] == 200
    assert "phone" in _names(served[0])


def test_an_older_app_that_says_nothing_is_taken_as_before(served):
    assert _announce(served)[0] == 200


@pytest.mark.parametrize("field", ["roaming", "roaming_allowed"])
def test_a_word_that_is_not_yes_or_no_is_refused(served, field):
    assert _announce(served, **{field: "yes"})[0] == 400
    assert "phone" not in _names(served[0])


def _links(agent):
    return {name for name, pid in agent._transport_ids.items() if pid in agent._transport_links}


def test_a_disabled_leg_loses_its_link_beside_an_enabled_one(tmp_path):
    agent = _bond(tmp_path, tiers=(1, 1))
    agent._transport.remove_link = lambda pid: None
    off, on = agent.paths
    assert _links(agent) == {off.name, on.name}
    off.config.enabled = False
    agent.sync_transport()
    assert _links(agent) == {on.name}


def test_a_disabled_leg_loses_its_link_also_when_it_is_the_only_one(tmp_path):
    agent = _bond(tmp_path, tiers=(1, 1))
    agent._transport.remove_link = lambda pid: None
    for path in agent.paths:
        path.config.enabled = False
    agent.sync_transport()
    assert _links(agent) == set()


def test_a_disabled_leg_on_trial_gets_no_link(tmp_path):
    agent = _bond(tmp_path, tiers=(1, 2))
    agent._transport.remove_link = lambda pid: None
    better, reserve = agent.paths
    better.held_out_since_ms = 1.0
    better.config.enabled = False
    agent.sync_transport()
    assert _links(agent) == {reserve.name}


def test_a_disabled_leg_does_not_set_the_tier(tmp_path):
    agent = _bond(tmp_path, tiers=(1, 2))
    better, reserve = agent.paths
    better.config.enabled = False
    assert policy.tier_legs(agent.paths) == [reserve]


def test_the_gate_that_never_starves_the_bond_leaves_a_disabled_leg_alone(tmp_path):
    agent = _bond(tmp_path, tiers=(1, 1))
    for path in agent.paths:
        path.effective_weight = 0
    off, other = agent.paths
    off.config.enabled = False
    other.state = PathState.DOWN
    agent._never_starve_the_bond()
    assert off.effective_weight == 0 and not off.last_leg


def test_a_disabled_lossy_leg_is_not_kept_as_the_last_one(tmp_path, monkeypatch):
    agent = _bond(tmp_path, tiers=(1, 1))
    monkeypatch.setattr(agent, "_withdrawn_for_loss", lambda p: True)
    agent._transport.link_loss_resolution_pct = lambda pid: 2.5
    from zippie.agent import _now_ms

    for path in agent.paths:
        path.state = PathState.DOWN
        path.effective_weight = 0
        path.rtt_ms = 20.0
        path.answered_at_ms = _now_ms()
    agent.paths[0].config.enabled = False
    assert [agent._still_delivers(p) for p in agent.paths] == [False, True]


def test_a_phone_does_not_join_the_tier_of_a_disabled_leg(tmp_path):
    agent = _bond(tmp_path, tiers=(1, 2))
    agent.paths[0].config.enabled = False
    assert agent.leg_roster._joinable_tier(agent.paths) == 2
