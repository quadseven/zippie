"""A better leg that lost probes is replaced once and comes back once (#775).

Live, after a restart of the packet engine, the tier 1 leg and the tier 2 phone took
turns every second for a minute. These tests drive the agent's own loss, join and tier
gates. Only the engine is a stand-in: it answers or loses each keepalive as told, and
keeps the loss record of a leg over a removal, as both real engines do.
"""

from __future__ import annotations

from itertools import groupby

import pytest

from zippie import agent as agent_module
from zippie import policy
from zippie.agent import BondAgent
from zippie.config import parse_config
from zippie.models import PathState

WINDOW = 40  # probes in the loss record, as in both engines


class _Engine:
    def __init__(self):
        self.links, self.record, self.loses, self.silent = {}, {}, set(), set()
        self.events = []

    def add_link(self, ep):
        self.links[ep.path_id] = [ep.weight, True]
        self.events.append(("add", ep.name))

    def remove_link(self, pid):
        del self.links[pid]
        self.events.append(("remove", pid))

    def set_link_weight(self, pid, weight):
        self.links[pid][0] = weight

    def set_link_health(self, pid, healthy):
        self.links[pid][1] = healthy

    def send_keepalives(self):
        for pid in self.links:
            record = self.record.setdefault(pid, [])
            record.append(pid in self.loses)
            del record[:-WINDOW]

    def link_rx_age_s(self, pid):
        if pid not in self.links:
            return None
        return 60.0 if pid in self.silent else 0.1

    def link_rtt_ms(self, pid):
        return 30.0 if False in self.record.get(pid, []) else None

    def link_loss_pct(self, pid):
        record = self.record.get(pid)
        return 100.0 * sum(record) / len(record) if record else None

    def link_loss_resolution_pct(self, pid):
        record = self.record.get(pid)
        return 100.0 / len(record) if record else None

    def link_bytes(self):
        return {}

    def carrying(self):
        return {pid for pid, (weight, healthy) in self.links.items() if weight > 0 and healthy}


class _Bond:
    """An agent with a tier 1 leg and a tier 2 leg, one pass every half second."""

    def __init__(self, tmp_path, monkeypatch):
        self.now = 1_000_000
        monkeypatch.setattr(agent_module, "_now_ms", lambda: self.now)
        self.agent = BondAgent(
            parse_config(
                {
                    "agent": {
                        "private_key": "cGtleQ==",
                        "state_dir": str(tmp_path / "state"),
                        "run_dir": str(tmp_path / "run"),
                    },
                    "home": {"endpoint": "203.0.113.1", "server_public_key": "c2VydmVy"},
                    "policy": {"datapath": "packet"},
                    "paths": [
                        {"name": "main", "interface": "main0", "tier": 1, "weight": 100},
                        {"name": "reserve", "interface": "reserve0", "tier": 2, "weight": 100},
                    ],
                }
            )
        )
        monkeypatch.setattr(self.agent, "_resolve_home_ip", lambda: "203.0.113.1")
        self.engine = self.agent._transport = _Engine()
        self.main, self.reserve = self.agent.paths
        for path in self.agent.paths:
            path.interface = path.name + "0"
        self.run(20)
        self.pid = dict(self.agent._transport_ids)
        assert self.engine.carrying() == {self.pid["main"]}
        self.engine.events.clear()

    def run(self, passes):
        carried = []
        for _ in range(passes):
            self.now += 500
            for path in self.agent.paths:
                self.agent._probe_packet_leg(path)
            policy.recompute(self.agent.paths, self.agent.config.policy)
            self.agent._gate_flapped_paths()
            self.agent.sync_transport()
            carried.append(self.engine.carrying())
        return carried

    def engine_restart(self, lost):
        """The new engine has no loss record, and its first probes are not answered."""
        self.engine.record.clear()
        self.run(1)
        self.engine.loses = {self.pid["main"]}
        carried = self.run(lost)
        self.engine.loses = set()
        return carried


@pytest.mark.parametrize("lost", [2, 4, 8])
def test_after_a_restart_the_reserve_carries_once_and_hands_back_once(tmp_path, monkeypatch, lost):
    bond = _Bond(tmp_path, monkeypatch)
    carried = bond.engine_restart(lost) + bond.run(150)

    main, reserve = bond.pid["main"], bond.pid["reserve"]
    turns = [legs for legs, _ in groupby([{main}, *carried])]
    assert turns == [{main}, {reserve}, {main}]
    # The leg on trial keeps its socket, so its round trip and address stay.
    assert bond.engine.events == [("add", "reserve"), ("remove", reserve)]


def test_the_reserve_carries_until_the_better_leg_is_let_back_in(tmp_path, monkeypatch):
    bond = _Bond(tmp_path, monkeypatch)
    carried = bond.engine_restart(8) + bond.run(150)
    assert all(len(legs) == 1 for legs in carried), "a pass with no leg, or with two"


def test_a_better_leg_alone_is_never_taken_out_for_a_reserve_that_is_down(tmp_path, monkeypatch):
    bond = _Bond(tmp_path, monkeypatch)
    bond.reserve.interface = None
    carried = bond.engine_restart(8) + bond.run(150)
    assert bond.engine.events == []
    assert carried[-1] == {bond.pid["main"]}


def test_a_reserve_that_lost_probes_is_not_kept_while_a_better_leg_carries(tmp_path, monkeypatch):
    # The reserve is the leg with the data limit, so it gets no probes in standby.
    bond = _Bond(tmp_path, monkeypatch)
    bond.main.interface = None
    bond.run(5)
    bond.engine.loses = {bond.pid["reserve"]}
    bond.run(10)
    bond.engine.loses = set()
    bond.main.interface = "main0"
    bond.run(100)
    assert bond.reserve.state is PathState.DEGRADED
    assert bond.pid["reserve"] not in bond.engine.links
    assert bond.engine.carrying() == {bond.pid["main"]}


def test_a_reserve_that_does_not_answer_gives_the_bond_back_at_once(tmp_path, monkeypatch):
    bond = _Bond(tmp_path, monkeypatch)
    bond.engine.silent = {bond.pid["reserve"]}
    carried = bond.engine_restart(8) + bond.run(150)
    # The first answer above the loss limit ends it: one leg is better than none.
    first = next(i for i, legs in enumerate(carried) if legs == {bond.pid["main"]} and i > 8)
    assert all(legs == {bond.pid["main"]} for legs in carried[first:])
