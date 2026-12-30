"""A short stall of the better leg stays a short stall.

Live, the only tier 1 leg fell silent for some seconds. Then the join gate and the tier
gate took turns: the leg let back in "because all were held out" set the tier at once and
took the reserve's link away, and a few seconds later the other way round. Each turn
opened new sockets, so neither leg had the time to prove itself, and a stall of some
seconds became 45 seconds without internet.

These tests drive the agent's own loss, join and tier gates, one pass a second as on the
router. Only the engine is a stand-in. It keeps to what both real engines do: a link that
has just been opened counts as heard now, has no round trip yet, and keeps the loss record
the leg had before.
"""

from __future__ import annotations

import pytest

from zippie import agent as agent_module
from zippie import policy
from zippie.agent import BondAgent
from zippie.config import parse_config

WINDOW = 40  # probes in the loss record, as in both engines
GRACE = 8  # seconds until a leg that went silent is judged: 6 of silence, then one pass


class _Engine:
    def __init__(self, clock):
        self.clock = clock
        self.links, self.record = {}, {}
        self.silent: set[int] = set()
        self.warm_up: dict[int, int] = {}
        self.opened, self.removed = [], []

    def add_link(self, ep):
        now = self.clock()
        self.links[ep.path_id] = {
            "weight": ep.weight,
            "healthy": True,
            "opened": now,
            "heard": now,
            "rtt": None,
            "reply": None,
        }
        self.opened.append(ep.name)

    def remove_link(self, pid):
        del self.links[pid]
        self.removed.append(pid)

    def set_link_weight(self, pid, weight):
        self.links[pid]["weight"] = weight

    def set_link_health(self, pid, healthy):
        self.links[pid]["healthy"] = healthy

    def answers(self, pid):
        ready = self.links[pid]["opened"] + 1000 * self.warm_up.get(pid, 0)
        return pid not in self.silent and self.clock() >= ready

    def send_keepalives(self):
        for pid, link in self.links.items():
            answered = self.answers(pid)
            if answered:
                link["heard"], link["rtt"], link["reply"] = self.clock(), 40.0, self.clock()
            record = self.record.setdefault(pid, [])
            record.append(not answered)
            del record[:-WINDOW]

    def link_rx_age_s(self, pid):
        link = self.links.get(pid)
        return None if link is None else (self.clock() - link["heard"]) / 1000

    def link_rtt_ms(self, pid):
        return self.links[pid]["rtt"] if pid in self.links else None

    def link_reply_id(self, pid):
        return self.links[pid]["reply"] if pid in self.links else None

    def link_loss_pct(self, pid):
        record = self.record.get(pid)
        return 100.0 * sum(record) / len(record) if record else None

    def link_loss_resolution_pct(self, pid):
        record = self.record.get(pid)
        return 100.0 / len(record) if record else None

    def link_bytes(self):
        return {}

    def used(self):
        """The legs that get payload."""
        return {p for p, link in self.links.items() if link["weight"] > 0 and link["healthy"]}


class _Bond:
    def __init__(self, tmp_path, monkeypatch, legs=("main", "reserve")):
        self.now = 1_000_000
        monkeypatch.setattr(agent_module, "_now_ms", lambda: self.now)
        paths = [
            {"name": "main", "interface": "main0", "tier": 1, "weight": 100},
            {"name": "reserve", "interface": "reserve0", "tier": 2, "weight": 100},
        ]
        self.agent = BondAgent(
            parse_config(
                {
                    "agent": {
                        "private_key": "cGtleQ==",
                        "state_dir": str(tmp_path / "state"),
                        "run_dir": str(tmp_path / "run"),
                    },
                    "home": {"endpoint": "203.0.113.1", "server_public_key": "c2VydmVy"},
                    "policy": {"datapath": "packet", "probe_interval_ms": 1000},
                    "paths": [p for p in paths if p["name"] in legs],
                }
            )
        )
        monkeypatch.setattr(self.agent, "_resolve_home_ip", lambda: "203.0.113.1")
        self.engine = self.agent._transport = _Engine(lambda: self.now)
        self.legs = {p.name: p for p in self.agent.paths}
        for path in self.agent.paths:
            path.interface = path.name + "0"
        self.run(60)
        self.pid = dict(self.agent._transport_ids)
        self.engine.opened.clear()
        self.engine.removed.clear()

    def run(self, seconds):
        """One name for each second: the leg that got the traffic through, or None."""
        through = []
        for _ in range(seconds):
            self.now += 1000
            for path in self.agent.paths:
                self.agent._probe_packet_leg(path)
            policy.recompute(self.agent.paths, self.agent.config.policy)
            self.agent._gate_flapped_paths()
            self.agent.sync_transport()
            names = {pid: name for name, pid in self.agent._transport_ids.items()}
            used = sorted(names[p] for p in self.engine.used() if self.engine.answers(p))
            through.append("+".join(used) or None)
        return through

    def silence(self, *legs):
        self.engine.silent = {self.pid[name] for name in legs}

    def stall(self, seconds, *legs):
        self.silence(*legs)
        through = self.run(seconds)
        self.silence()
        return through


def _reserve_that_starts_slowly(tmp_path, monkeypatch):
    """The first two probes over a new socket get no answer: a phone has to wake."""
    bond = _Bond(tmp_path, monkeypatch)
    bond.engine.warm_up = {bond.agent._allocate_transport_pid("reserve"): 2}
    return bond


def _turns(through):
    """The legs in the order they carried, seconds without any left out."""
    seen = [leg for leg in through if leg]
    return [leg for i, leg in enumerate(seen) if i == 0 or seen[i - 1] != leg]


@pytest.mark.parametrize("stall", [8, 12, 20, 40, 90])
def test_the_reserve_carries_through_the_whole_stall(tmp_path, monkeypatch, stall):
    bond = _reserve_that_starts_slowly(tmp_path, monkeypatch)
    through = bond.stall(stall, "main") + bond.run(240)

    assert None not in through[GRACE:], "the bond carried nothing after the reserve was up"
    assert _turns(through) == ["reserve", "main"]
    assert bond.engine.removed.count(bond.agent._transport_ids["reserve"]) == 1


def test_the_reserve_rests_again_soon_after_the_better_leg_is_back(tmp_path, monkeypatch):
    # The reserve is the leg with the data limit.
    bond = _reserve_that_starts_slowly(tmp_path, monkeypatch)
    bond.stall(20, "main")
    through = bond.run(240)
    assert through.index("main") <= 60
    assert set(through[through.index("main") :]) == {"main"}


def test_a_better_leg_that_answers_again_is_released_first(tmp_path, monkeypatch):
    # The reserve is gone before the better leg has earned its way back.
    bond = _reserve_that_starts_slowly(tmp_path, monkeypatch)
    bond.stall(8, "main")
    bond.silence("reserve")
    through = bond.run(60)
    assert None not in through[GRACE:]
    assert through[-1] == "main"


def test_two_silent_legs_come_back_when_one_of_them_answers(tmp_path, monkeypatch):
    bond = _reserve_that_starts_slowly(tmp_path, monkeypatch)
    assert set(bond.stall(60, "main", "reserve")) == {None}
    through = bond.run(240)
    assert None not in through[GRACE:]
    assert through[-1] == "main"


def test_a_leg_alone_is_judged_as_before(tmp_path, monkeypatch):
    bond = _Bond(tmp_path, monkeypatch, legs=("main",))
    bond.stall(20, "main")
    # One second goes by until the agent has seen the first answer.
    assert bond.run(60)[1:] == ["main"] * 59
