"""The last leg that still delivers keeps carrying, however lossy it is (#781).

At 15 percent loss a leg counts as down so that another takes over. With no other leg
that left the bond with nothing: the engine sends only on a healthy link, so it threw
away every packet although the leg still delivered most of them.

Same bond and engine stand-in as test_tier_swap_once.py, here with probe ids, because
the rule asks when a probe was last ANSWERED and not when a byte last came in.
"""

from __future__ import annotations

import logging
from itertools import groupby

import pytest
from test_tier_swap_once import _Bond, _Engine

from zippie.models import PathState

# 8 of the last 40 probes lost is 20 percent, over the default limit of 15.
ONE_IN_FIVE = [False, False, False, False, True]


class _Probes(_Engine):
    """Loses the main leg's probes by a repeating pattern and numbers the answers."""

    def __init__(self):
        super().__init__()
        self.pattern, self.count, self.reply = {}, 0, {}

    def send_keepalives(self):
        self.count += 1
        for pid, pattern in self.pattern.items():
            if pattern[self.count % len(pattern)]:
                self.loses.add(pid)
            else:
                self.loses.discard(pid)
        super().send_keepalives()
        for pid in self.links:
            if not self.record[pid][-1]:
                self.reply[pid] = self.count

    def link_reply_id(self, pid):
        return self.reply.get(pid)


@pytest.fixture()
def bond(tmp_path, monkeypatch):
    monkeypatch.setattr("test_tier_swap_once._Engine", _Probes)
    return _Bond(tmp_path, monkeypatch)


def _alone(bond):
    bond.reserve.interface = None
    bond.run(2)


def test_a_lone_leg_with_heavy_loss_keeps_carrying(bond):
    _alone(bond)
    bond.engine.pattern = {bond.pid["main"]: ONE_IN_FIVE}
    carried = bond.run(200)
    assert bond.main.loss_pct == 20.0
    assert all(legs == {bond.pid["main"]} for legs in carried)


def test_it_is_shown_as_degraded_with_its_real_loss(bond):
    _alone(bond)
    bond.engine.pattern = {bond.pid["main"]: ONE_IN_FIVE}
    bond.run(100)
    row = bond.agent._path_status(bond.main)
    assert (row["state"], row["loss_pct"], row["in_bond"]) == ("degraded", 20.0, True)
    assert row["effective_weight"] == bond.agent.config.policy.weight_floor
    assert "the only leg" in row["last_error"]


def test_the_log_says_it_once_and_not_once_per_pass(bond, caplog):
    _alone(bond)
    bond.engine.pattern = {bond.pid["main"]: ONE_IN_FIVE}
    with caplog.at_level(logging.WARNING):
        bond.run(200)
    assert sum("it is the only leg" in r.getMessage() for r in caplog.records) == 1


@pytest.mark.parametrize(("before", "misses"), [(0, 4), (40, 6)])
def test_a_leg_that_dies_goes_down_as_fast_as_before(bond, before, misses):
    """15 percent of 40 probes are 6, and of the first 26 they are 4."""
    _alone(bond)
    bond.run(before)
    bond.engine.pattern = {bond.pid["main"]: [True]}
    carried = bond.run(12)
    assert [bool(legs) for legs in carried].index(False) == misses
    assert not any(carried[misses:])


def test_a_dead_uplink_is_not_kept_by_what_still_comes_in(bond):
    # link_rx_age_s stays fresh in this engine: home's data still arrives.
    _alone(bond)
    bond.engine.pattern = {bond.pid["main"]: ONE_IN_FIVE}
    bond.run(100)
    bond.engine.pattern = {bond.pid["main"]: [True]}
    carried = bond.run(20)
    assert not any(carried[7:])


def test_a_lossy_leg_still_brings_the_reserve_in_and_steps_aside(bond):
    bond.engine.pattern = {bond.pid["main"]: ONE_IN_FIVE}
    carried = bond.run(300)
    reserve = bond.pid["reserve"]
    first = carried.index({reserve})
    assert first < 41, "the reserve must come as soon as the loss window shows it"
    assert all(legs == {reserve} for legs in carried[first:])
    assert bond.main.state is PathState.DOWN


def test_a_reserve_that_appears_later_takes_over(bond):
    _alone(bond)
    bond.engine.pattern = {bond.pid["main"]: ONE_IN_FIVE}
    assert bond.run(100)[-1] == {bond.pid["main"]}
    bond.reserve.interface = "reserve0"
    carried = bond.run(100)
    assert all(len(legs) == 1 for legs in carried)
    assert carried[-1] == {bond.pid["reserve"]}
    assert bond.agent._path_status(bond.main)["state"] == "down"


def test_two_lossy_legs_do_not_take_turns(bond):
    main, reserve = bond.pid["main"], bond.pid["reserve"]
    bond.engine.pattern = {main: ONE_IN_FIVE, reserve: ONE_IN_FIVE}
    carried = bond.run(400)[100:]
    assert all(carried)
    assert len([1 for _ in groupby(carried)]) <= 3


def test_a_last_leg_that_loses_its_uplink_reads_down_at_once(bond, monkeypatch):
    # The route needs a real delivery counter and is not what this test asks about.
    monkeypatch.setattr(bond.agent, "_nexthops", lambda: [])
    monkeypatch.setattr(bond.agent, "_install_default_route", lambda hops: False)
    _alone(bond)
    bond.engine.pattern = {bond.pid["main"]: ONE_IN_FIVE}
    bond.run(100)
    bond.agent._on_uplink_addr_loss("main0")
    assert bond.agent._path_status(bond.main)["state"] == "down"
    bond.agent.sync_transport()
    assert bond.engine.carrying() == set()


@pytest.mark.parametrize("lost", [2, 4, 5])
def test_a_lone_leg_carries_from_its_first_answer_after_a_restart(bond, lost):
    # Two lost probes of the first 13 are 15 percent, so a start alone took it down.
    _alone(bond)
    bond.engine_restart(lost)
    carried = bond.run(60)
    assert all(legs == {bond.pid["main"]} for legs in carried[1:])


def test_the_leg_that_is_kept_stays_when_the_other_turns_less_lossy(bond):
    bond.reserve.config.tier = 1
    better, worse = ONE_IN_FIVE * 16, [False, True] * 40
    bond.engine.pattern = {
        bond.pid["main"]: better + worse,
        bond.pid["reserve"]: worse + better,
    }
    carried = bond.run(700)[100:]
    assert len([1 for _ in groupby(carried)]) == 1
