"""A new agent that takes the engine over leaves the clients' route alone (#806).

It has proven nothing yet, and an agent that has proven nothing withdraws the
default route: right after a crash with a dead tunnel, wrong when the tunnel never
stopped. So the route is held for a short time, and only on the engine's word.
"""

from __future__ import annotations

import pytest

from zippie import agent as agent_module
from zippie import net
from zippie.agent import (
    PACKET_IFACE,
    PACKET_PROVE_BULK_MISS_STREAK,
    ROUTE_HOLD_ASK_S,
    ROUTE_HOLD_S,
    BondAgent,
)
from zippie.config import parse_config
from zippie.models import PathState

OURS = {"dst": "default", "dev": PACKET_IFACE, "metric": net.ZIPPIE_ROUTE_METRIC}


class Engine:
    """What the agent sees of a datapath that was taken over."""

    engine = "go"
    links_applied = True

    def __init__(self, legs=None, *, heard=0.5, may_hold=True):
        self.legs = {"eth": 3} if legs is None else legs
        self.heard = heard
        self.may_hold = may_hold
        self.told_proven = 0

    def take_over(self):
        return dict(self.legs)

    def last_heard_s(self):
        return self.heard

    def proven(self):
        self.told_proven += 1

    def run(self):
        pass

    def close(self):
        pass


@pytest.fixture()
def clock(monkeypatch):
    now = [1000.0]
    monkeypatch.setattr(agent_module.time, "monotonic", lambda: now[0])
    return now


@pytest.fixture()
def begin(tmp_path, monkeypatch, clock):
    calls, kicks = [], []
    monkeypatch.setattr(net, "ip_route_replace_multipath", lambda hops: calls.append(list(hops)))
    monkeypatch.setattr(net, "foreign_default_route_exists", lambda *a, **k: False)

    def _begin(engine, *, routes=(OURS,)):
        monkeypatch.setattr(net, "default_routes", lambda: list(routes))
        monkeypatch.setattr("zippie.datapath_port.make_datapath", lambda *a, **k: engine)
        agent = BondAgent(
            parse_config(
                {
                    "agent": {"state_dir": str(tmp_path), "run_dir": str(tmp_path)},
                    "home": {"endpoint": "home.example", "server_public_key": "k"},
                    "policy": {
                        "datapath": "packet",
                        "datapath_impl": "go",
                        "engine_outlives_agent": True,
                    },
                    "paths": [{"name": "eth", "interface": "eth0"}],
                }
            )
        )
        monkeypatch.setattr(agent, "_packet_prover", lambda *a: None)
        monkeypatch.setattr(agent, "_start_relay_waker", lambda: None)
        monkeypatch.setattr(agent, "_pin_packet_endpoint", lambda **k: None)
        monkeypatch.setattr(agent._resolver, "kick", lambda why: kicks.append(why))
        agent.start_transport()
        agent.calls, agent.kicks = calls, kicks
        return agent

    return _begin


def one_pass(agent):
    with agent._lock:
        agent._install_default_route(agent._nexthops())


def test_the_route_stays_until_the_first_answer(begin, clock):
    """Even before the agent knows a leg: a phone has yet to announce itself."""
    agent = begin(Engine({"phone": 4}))
    for _ in range(3):
        one_pass(agent)
        clock[0] += 1
    assert agent.calls == [] and agent.kicks == []

    agent.paths[0].interface = "eth0"
    agent._record_bulk_ping(True)
    clock[0] += ROUTE_HOLD_S
    one_pass(agent)
    assert agent.calls == [] and agent.kicks == []
    assert agent._transport.told_proven == 1


def test_an_engine_that_does_not_deliver_loses_the_route_when_the_time_is_over(begin, clock):
    agent = begin(Engine())
    one_pass(agent)
    assert agent.calls == []
    clock[0] += ROUTE_HOLD_S + 0.1
    one_pass(agent)
    assert agent.calls == [[]]


def test_three_missed_answers_end_the_hold(begin):
    agent = begin(Engine())
    for _ in range(PACKET_PROVE_BULK_MISS_STREAK):
        one_pass(agent)
        assert agent.calls == []
        agent._record_bulk_ping(False)
    one_pass(agent)
    assert agent.calls == [[]]


@pytest.mark.parametrize("heard", [None, 30.0])
def test_legs_that_do_not_answer_at_once_end_the_hold(begin, clock, heard):
    """An idle bond was last heard while an agent still asked its legs, so they are
    asked at the takeover and get a moment to answer."""
    agent = begin(Engine(heard=heard))
    one_pass(agent)
    assert agent.calls == []
    clock[0] += ROUTE_HOLD_ASK_S + 0.1
    one_pass(agent)
    assert agent.calls == [[]]


def test_a_second_takeover_without_an_answer_holds_nothing(begin):
    agent = begin(Engine(may_hold=False))
    one_pass(agent)
    assert agent.calls == [[]]


def test_without_a_takeover_a_route_left_behind_goes_at_once(begin):
    agent = begin(Engine({}))
    one_pass(agent)
    assert agent.calls == [[]]


def test_a_route_that_was_not_there_is_not_made(begin):
    agent = begin(Engine(), routes=({**OURS, "dev": "eth0", "metric": 20},))
    one_pass(agent)
    assert [hops for hops in agent.calls if hops] == []


def test_the_last_leg_that_goes_ends_the_hold(begin):
    agent = begin(Engine())
    agent.paths[0].interface = "eth0"
    one_pass(agent)
    agent.paths[0].interface = None
    agent._end_route_hold_without_a_leg()
    one_pass(agent)
    assert agent.calls == [[]]


@pytest.mark.parametrize("lost", ["_on_uplink_addr_loss", "_on_uplink_route_loss"])
def test_an_uplink_that_is_lost_ends_the_hold_at_once(begin, monkeypatch, lost):
    """By the monitor's own way in, without waiting for a pass."""
    agent = begin(Engine())
    monkeypatch.setattr(agent._tunnels.uplink, "renew", lambda ifname: None)
    agent.paths[0].interface = "eth0"
    agent.paths[0].state = PathState.UP
    one_pass(agent)
    assert agent.calls == []
    getattr(agent, lost)("eth0")
    assert agent.calls == [[]]


def test_the_legs_keep_their_numbers(begin):
    agent = begin(Engine({"phone": 0, "eth": 3}))
    assert agent._allocate_transport_pid("eth") == 3
    assert agent._allocate_transport_pid("new") == 1
    assert agent._allocate_transport_pid("phone") == 0


@pytest.mark.parametrize("why", ["not allowed", "no route", "hold ended"])
def test_the_first_answer_counts_whether_the_route_was_held_or_not(begin, why):
    """Else one takeover without an answer would bar the hold for good."""
    engine = Engine(may_hold=why != "not allowed")
    agent = begin(engine, routes=() if why == "no route" else (OURS,))
    one_pass(agent)
    if why == "hold ended":
        agent._end_route_hold_without_a_leg()
    agent._record_bulk_ping(True)
    agent._record_bulk_ping(True)
    assert engine.told_proven == 1


@pytest.mark.parametrize(
    "policy", [{"datapath_impl": "go"}, {"datapath_impl": "python"}, {"datapath": "route"}]
)
def test_an_agent_without_the_setting_ends_what_was_left(tmp_path, monkeypatch, policy):
    ended = []
    monkeypatch.setattr("zippie.go_datapath.end_left_engine", ended.append)
    monkeypatch.setattr("zippie.datapath_port.make_datapath", lambda *a, **k: Engine())
    agent = BondAgent(
        parse_config(
            {
                "agent": {"state_dir": str(tmp_path), "run_dir": str(tmp_path)},
                "home": {"endpoint": "home.example", "server_public_key": "k"},
                "policy": {"datapath": "packet", **policy},
                "paths": [{"name": "eth", "interface": "eth0"}],
            }
        )
    )
    monkeypatch.setattr(agent, "_packet_prover", lambda *a: None)
    monkeypatch.setattr(agent, "_start_relay_waker", lambda: None)
    agent.start_transport()
    assert ended == [tmp_path / "datapath.sock"]


@pytest.mark.parametrize("legs, adopt", [({"eth": 3}, True), ({}, False)])
def test_the_first_whole_pass_leaves_the_firewall_and_the_resolver_alone(
    begin, monkeypatch, legs, adopt
):
    asked = []
    monkeypatch.setattr(net, "ensure_firewall", lambda ifaces, **k: asked.append(k.get("adopt")))
    agent = begin(Engine(legs))
    if not legs:
        monkeypatch.setattr(agent, "_nexthops", lambda: [(PACKET_IFACE, 1)])
    agent.apply_policy()
    agent.apply_policy()
    # Once: the self-heal of a later pass must rebuild again.
    assert asked == [True if adopt else None, None]
    if adopt:
        assert agent.kicks == [] and [] not in agent.calls
