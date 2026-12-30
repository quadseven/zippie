"""A leg at sustained total loss leaves the bond and returns only by proving itself.

THE FIELD CASE (2026-12-20/21). A phone leg that had left the network and a
satellite leg with a dead path both sat on probation at the weight floor while
losing every packet, cycling "held out, probation, re-admitted" every few
seconds. The probation timer (#61) exists so a lossy but working leg is never
excluded forever; it was also readmitting a leg that delivered nothing.

WHAT THIS FILE PINS, at the join gate with the same fake clock and the same
three-leg bond test_probation_is_bounded.py uses:

  * a leg the far end has answered, then read at total loss for the whole
    eviction window, is evicted: weight 0, no probation, a named message, one
    log line and one event
  * the probation timer cannot readmit it; a single answered pass does not
    either; a full join streak or sustained packet progress does
  * partial loss and never-answered legs behave exactly as before
  * invalid policy values clamp toward evicting sooner
  * primary selection never prefers an evicted, probation or dead-loss leg
    over a clean one, sticky primary included
  * the all-legs fallback still carries something, and an evicted leg stays a
    link so its keepalives keep flowing
"""

from __future__ import annotations

import logging

import pytest

from zippie import agent as agent_mod
from zippie import policy
from zippie.agent import BondAgent
from zippie.config import parse_config
from zippie.models import BondMode, PathConfig, PathMatch, PathRuntime, PathState, PolicyConfig

PASS_MS = 500
WINDOW_MS = 120_000
WINDOW_PASSES = WINDOW_MS // PASS_MS


@pytest.fixture()
def clock(monkeypatch):
    now = {"ms": 1_700_000_000_000}
    monkeypatch.setattr(agent_mod, "_now_ms", lambda: now["ms"])

    def tick(ms: int = PASS_MS) -> None:
        now["ms"] += ms

    return tick


def _agent(tmp_path, **policy_cfg) -> BondAgent:
    base = {"datapath": "packet", "join_streak_min": 8}
    base.update(policy_cfg)
    a = BondAgent(
        parse_config(
            {
                "agent": {
                    "private_key": "cGtleQ==",
                    "state_dir": str(tmp_path),
                    "run_dir": str(tmp_path / "run"),
                },
                "home": {
                    "endpoint": "h:51900",
                    "server_public_key": "c2VydmVy",
                    "address_cidr": "192.0.2.10/24",
                    "ports": [51900],
                },
                "policy": base,
                "paths": [
                    {"name": "dead", "interface": "eth0"},
                    {"name": "steady", "interface": "eth1"},
                    {"name": "ghost", "interface": "eth2"},
                ],
            }
        )
    )
    ifaces = {"dead": "eth0", "steady": "eth1", "ghost": "eth2"}
    for leg in a.paths:
        leg.interface = ifaces[leg.name]
    events: list[tuple[str, list[str]]] = []
    a.telemetry.emit_count = lambda name, value, tags: events.append((name, tags))
    a.events = events
    return a


def _steady(a: BondAgent):
    leg = a.paths[1]
    leg.state = PathState.UP
    leg.effective_weight = 100
    leg.has_ever_answered = True
    leg.rtt_ms = 30.0
    leg.loss_pct = 0.0
    return leg


def _dead_reading(leg) -> None:
    """What the probe leaves on a leg that answered once and now answers nothing."""
    leg.has_ever_answered = True
    leg.state = PathState.DEGRADED
    leg.rtt_ms = None
    leg.loss_pct = 100.0
    leg.effective_weight = 40


def _answering_reading(leg, *, state=PathState.UP) -> None:
    leg.state = state
    leg.rtt_ms = 80.0
    leg.loss_pct = 0.0
    leg.effective_weight = 100


def _run_dead(a, leg, clock, passes: int) -> None:
    for _ in range(passes):
        _dead_reading(leg)
        a._gate_flapped_paths()
        clock()


def _evict(a, leg, clock) -> None:
    _run_dead(a, leg, clock, WINDOW_PASSES + 2)
    assert leg.evicted, "setup: the leg should be evicted by now"


# ----------------------------------------------------------------- eviction
def test_sustained_total_loss_evicts_within_the_window(tmp_path, clock):
    a = _agent(tmp_path)
    _steady(a)
    leg = a.paths[0]

    evicted_at = None
    for i in range(WINDOW_PASSES * 2):
        _dead_reading(leg)
        a._gate_flapped_paths()
        if evicted_at is None and leg.evicted:
            evicted_at = i * PASS_MS
        clock()

    assert evicted_at is not None, "a leg at 100% loss for twice the window was never evicted"
    assert WINDOW_MS <= evicted_at <= WINDOW_MS + 2 * PASS_MS
    assert leg.effective_weight == 0
    assert leg.on_probation is False
    assert leg.evicted_since_ms is not None
    assert "evicted" in (leg.last_error or "")
    assert "100% loss for" in (leg.last_error or "")


def test_a_leg_is_not_evicted_before_the_window_ends(tmp_path, clock):
    a = _agent(tmp_path)
    _steady(a)
    leg = a.paths[0]
    _run_dead(a, leg, clock, WINDOW_PASSES - 4)
    assert leg.evicted is False


def test_the_dead_run_must_be_unbroken(tmp_path, clock):
    """One pass below the threshold restarts the window, so a flapping leg is not evicted."""
    a = _agent(tmp_path)
    _steady(a)
    leg = a.paths[0]
    for i in range(WINDOW_PASSES * 2):
        _dead_reading(leg)
        if i % (WINDOW_PASSES // 2) == 0:
            leg.loss_pct = 60.0
        a._gate_flapped_paths()
        clock()
    assert leg.evicted is False


def test_eviction_logs_once_and_emits_one_event(tmp_path, clock, caplog):
    a = _agent(tmp_path)
    _steady(a)
    leg = a.paths[0]
    with caplog.at_level(logging.WARNING, logger=agent_mod.log.name):
        _run_dead(a, leg, clock, WINDOW_PASSES * 3)
    lines = [r for r in caplog.records if "evicted from the bond" in r.getMessage()]
    assert len(lines) == 1
    assert [e for e in a.events if e[0] == "leg_evicted"] == [("leg_evicted", ["path:dead"])]


def test_the_probation_timer_cannot_readmit_an_evicted_leg(tmp_path, clock):
    """It answers a little (so the gate judges it) for far longer than probation_after_ms."""
    a = _agent(tmp_path)
    _steady(a)
    leg = a.paths[0]
    _evict(a, leg, clock)

    for i in range(400):  # 200 s, against a 30 s probation bound
        _answering_reading(leg, state=PathState.DEGRADED)
        # Answers one pass in three: the streak never finishes, the timer would
        # have granted probation long ago.
        if i % 3:
            leg.state = PathState.DOWN
            leg.effective_weight = 0
        a._gate_flapped_paths()
        clock()
        assert leg.on_probation is False
        assert leg.evicted is True


def test_a_single_answered_pass_does_not_readmit(tmp_path, clock):
    a = _agent(tmp_path)
    _steady(a)
    leg = a.paths[0]
    _evict(a, leg, clock)

    _answering_reading(leg)
    a._gate_flapped_paths()
    assert leg.evicted is True
    assert leg.effective_weight == 0
    assert "proving ladder" in (leg.last_error or "")
    clock()

    _dead_reading(leg)
    a._gate_flapped_paths()
    assert a._join_streak["dead"] == 0.0, "a miss must send the ladder back to the bottom"


def test_the_ladder_starts_from_the_bottom_not_the_old_streak(tmp_path, clock):
    a = _agent(tmp_path)
    _steady(a)
    leg = a.paths[0]
    a._join_streak["dead"] = 7.5
    _evict(a, leg, clock)
    assert a._join_streak["dead"] == 0.0

    _answering_reading(leg)
    a._gate_flapped_paths()
    assert a._join_streak["dead"] == 1.0


def test_a_full_join_streak_readmits_once(tmp_path, clock, caplog):
    a = _agent(tmp_path)
    _steady(a)
    leg = a.paths[0]
    _evict(a, leg, clock)

    with caplog.at_level(logging.WARNING, logger=agent_mod.log.name):
        for _ in range(8):
            _answering_reading(leg)
            a._gate_flapped_paths()
            clock()
        for _ in range(4):
            _answering_reading(leg)
            a._gate_flapped_paths()
            clock()

    assert leg.evicted is False
    assert leg.evicted_since_ms is None
    assert leg.effective_weight > 0
    assert leg.last_error is None
    lines = [r for r in caplog.records if "readmitted after eviction" in r.getMessage()]
    assert len(lines) == 1
    assert [e[0] for e in a.events if e[0] == "leg_readmitted"] == ["leg_readmitted"]


def test_sustained_progress_readmits_at_the_floor(tmp_path, clock, monkeypatch):
    a = _agent(tmp_path)
    _steady(a)
    leg = a.paths[0]
    _evict(a, leg, clock)
    monkeypatch.setattr(a, "_sustained_progress", lambda p, now: True)

    _answering_reading(leg, state=PathState.DEGRADED)
    a._gate_flapped_paths()

    assert leg.evicted is False
    assert leg.on_probation is True
    assert 0 < leg.effective_weight <= a.config.policy.weight_floor


# ------------------------------------------------------- what must not move
def test_partial_loss_keeps_the_probation_behaviour(tmp_path, clock):
    a = _agent(tmp_path)
    _steady(a)
    leg = a.paths[0]
    leg.has_ever_answered = True
    a._flapped.add("dead")
    for i in range(WINDOW_PASSES):
        if i % 3 == 0:
            leg.state, leg.effective_weight, leg.loss_pct = PathState.DOWN, 0, 33.0
        else:
            leg.state, leg.effective_weight, leg.loss_pct = PathState.DEGRADED, 40, 33.0
        leg.rtt_ms = 200.0
        a._gate_flapped_paths()
        clock()
    assert leg.evicted is False
    assert leg.on_probation or leg.effective_weight > 0


def test_a_never_answered_leg_is_never_evicted(tmp_path, clock):
    a = _agent(tmp_path)
    _steady(a)
    ghost = a.paths[0]
    for _ in range(WINDOW_PASSES * 2):
        _dead_reading(ghost)
        ghost.has_ever_answered = False
        a._gate_flapped_paths()
        clock()
    assert ghost.evicted is False
    assert ghost.on_probation is False


def test_a_leg_with_no_interface_is_left_to_the_withdraw_paths(tmp_path, clock):
    a = _agent(tmp_path)
    _steady(a)
    leg = a.paths[0]
    leg.interface = None
    _run_dead(a, leg, clock, WINDOW_PASSES * 2)
    assert leg.evicted is False


def test_all_legs_evicted_still_uses_the_fallback(tmp_path, clock):
    a = _agent(tmp_path)
    steady = _steady(a)
    dead = a.paths[0]
    for _ in range(WINDOW_PASSES + 2):
        _dead_reading(dead)
        _dead_reading(steady)
        steady.rtt_ms = None
        a._gate_flapped_paths()
        clock()
    assert dead.evicted and steady.evicted
    carrying = [p.name for p in a.paths if p.effective_weight > 0]
    assert carrying, "every leg evicted must not turn a degraded bond into no bond"


def _black_out(a, clock) -> None:
    """Every answered leg silent past the window: a long tunnel, a parked car."""
    dead, steady = a.paths[0], a.paths[1]
    for _ in range(WINDOW_PASSES + 2):
        _dead_reading(dead)
        _dead_reading(steady)
        a._gate_flapped_paths()
        clock()
    assert dead.evicted and steady.evicted, "setup: both legs should be evicted"


@pytest.mark.parametrize("returning", [1, 2], ids=["one-leg", "both-legs"])
def test_a_leg_back_through_the_fallback_is_no_longer_evicted(tmp_path, clock, returning):
    a = _agent(tmp_path)
    _steady(a)
    _black_out(a, clock)
    back = a.paths[:returning]

    for _ in range(40):
        for leg in back:
            _answering_reading(leg)
        for leg in a.paths[returning:2]:
            _dead_reading(leg)
        a._gate_flapped_paths()
        clock()

    assert [leg.evicted for leg in back] == [False] * returning
    # An evicted leg is never chosen, even alone, so a primary proves the flag
    # no longer holds the leg out of the choice.
    assert policy.select_primary(list(back), BondMode.PREFER) is not None


def test_one_evicted_leg_released_while_the_other_blinks_down_is_readmitted(tmp_path, clock):
    a = _agent(tmp_path)
    steady = _steady(a)
    leg = a.paths[0]
    _evict(a, leg, clock)

    # The good leg misses one pass just as the evicted one answers again, so
    # nothing carries and the all-legs fallback releases the evicted leg.
    _answering_reading(leg)
    steady.state, steady.effective_weight = PathState.DOWN, 0
    a._gate_flapped_paths()
    assert leg.effective_weight > 0, "setup: the fallback should release the leg"
    clock()

    _answering_reading(leg)
    _answering_reading(steady)
    a._gate_flapped_paths()

    assert leg.evicted is False
    assert leg.evicted_since_ms is None


def _carried_with_short_silences(a, clock) -> list[bool]:
    """The first leg answers for 3.5 s, misses one pass, and repeats, beside a good one."""
    leg, other = a.paths[0], a.paths[1]
    leg.has_ever_answered = True
    carried = []
    for i in range(400):
        _answering_reading(leg)
        if i % 8 == 7:
            leg.state, leg.effective_weight = PathState.DOWN, 0
            leg.rtt_ms, leg.loss_pct = None, 25.0
        _answering_reading(other)
        a._gate_flapped_paths()
        carried.append(leg.effective_weight > 0)
        clock()
    return carried


def test_a_blackout_leaves_the_tolerance_for_short_silences(tmp_path, clock):
    """The expected pattern is the same leg's with no blackout before it."""

    def run(state_dir, *, blackout: bool) -> list[bool]:
        a = _agent(state_dir)
        _steady(a)
        if blackout:
            _black_out(a, clock)
        for _ in range(40):
            _answering_reading(a.paths[0])
            _answering_reading(a.paths[1])
            a._gate_flapped_paths()
            clock()
        return _carried_with_short_silences(a, clock)

    control = run(tmp_path / "control", blackout=False)
    # A silence costs one point of the join streak, so a proven leg is soon back.
    assert sum(control) > len(control) // 3, "setup: the leg should carry between silences"
    assert run(tmp_path / "blackout", blackout=True) == control


def test_the_fallback_prefers_a_leg_that_is_not_evicted(tmp_path, clock):
    a = _agent(tmp_path)
    dead = a.paths[0]
    other = a.paths[1]
    _evict(a, dead, clock)
    _dead_reading(dead)
    other.state = PathState.DEGRADED
    other.has_ever_answered = True
    other.rtt_ms = 50.0
    other.loss_pct = 20.0
    other.effective_weight = 0
    a._flapped.add("steady")
    a._gate_flapped_paths()
    assert other.effective_weight > 0
    assert dead.effective_weight == 0


def test_an_evicted_leg_stays_a_link_for_keepalives(tmp_path):
    a = _agent(tmp_path)
    leg = a.paths[0]
    pid = a._allocate_transport_pid("dead")
    a._transport_links.add(pid)
    remote = ("203.0.113.9", 51900)
    a._link_remotes[pid] = remote
    a._link_devices[pid] = leg.interface

    assert a._keep_loss_probe(leg, pid, remote, tier=1) is False
    leg.evicted = True
    assert a._keep_loss_probe(leg, pid, remote, tier=1) is True


# ------------------------------------------------------------------ policy
@pytest.mark.parametrize(
    ("raw", "expected"),
    [(-5, 0), (0, 0), (60_000, 60_000), (10**12, policy.EVICT_AFTER_MS_MAX)],
)
def test_the_window_clamps_toward_evicting_sooner(raw, expected):
    assert policy.evict_after_ms_for(PolicyConfig(evict_after_ms=raw)) == expected


@pytest.mark.parametrize(
    ("raw", "expected"), [(-3.0, 1.0), (0.0, 1.0), (80.0, 80.0), (250.0, 100.0)]
)
def test_the_loss_threshold_clamps_into_range(raw, expected):
    assert policy.evict_loss_pct_for(PolicyConfig(evict_loss_pct=raw)) == expected


def test_defaults_and_config_loader():
    defaults = PolicyConfig()
    assert defaults.evict_after_ms == 120_000
    assert defaults.evict_loss_pct == 100.0


def test_a_clamped_zero_window_evicts_on_the_first_dead_pass(tmp_path, clock):
    a = _agent(tmp_path, evict_after_ms=-1)
    _steady(a)
    leg = a.paths[0]
    _run_dead(a, leg, clock, 2)
    assert leg.evicted is True


def test_a_lower_loss_threshold_counts_as_dead(tmp_path, clock):
    a = _agent(tmp_path, evict_loss_pct=90.0)
    _steady(a)
    leg = a.paths[0]
    for _ in range(WINDOW_PASSES + 2):
        _dead_reading(leg)
        leg.loss_pct = 95.0
        a._gate_flapped_paths()
        clock()
    assert leg.evicted is True


# ------------------------------------------------------ primary selection
def _leg(name, **kw):
    cfg = PathConfig(name=name, match=PathMatch(type="interface", interface="eth0"))
    p = PathRuntime(name=name, config=cfg)
    p.state = PathState.UP
    p.effective_weight = 50
    p.rtt_ms = 40.0
    p.loss_pct = 0.0
    for key, value in kw.items():
        setattr(p, key, value)
    return p


@pytest.mark.parametrize("mode", [BondMode.PREFER, BondMode.FAILOVER, BondMode.AGGREGATE])
@pytest.mark.parametrize("flaw", [{"evicted": True}, {"on_probation": True}, {"loss_pct": 100.0}])
def test_a_flawed_leg_is_never_chosen_over_a_clean_one(mode, flaw):
    flawed = _leg("a-flawed", rtt_ms=5.0, effective_weight=90, **flaw)
    clean = _leg("z-clean", rtt_ms=300.0, effective_weight=10)
    assert policy.select_primary([flawed, clean], mode) == "z-clean"


@pytest.mark.parametrize("flaw", [{"evicted": True}, {"on_probation": True}, {"loss_pct": 100.0}])
def test_sticky_primary_does_not_hold_a_flawed_leg(flaw):
    pol = PolicyConfig(mode=BondMode.PREFER, sticky_primary_ms=60_000)
    flawed = _leg("a-flawed", **flaw)
    clean = _leg("z-clean")
    assert (
        policy.select_primary([flawed, clean], pol.mode, current="a-flawed", policy=pol)
        == "z-clean"
    )


@pytest.mark.parametrize("mode", [BondMode.PREFER, BondMode.FAILOVER, BondMode.AGGREGATE])
@pytest.mark.parametrize("pol", [None, PolicyConfig()], ids=["no-policy", "default-policy"])
@pytest.mark.parametrize("loss", [0.0, 1.0, 40.0, 99.9])
def test_an_ordinary_leg_is_not_flawed_for_losing_some_packets(mode, pol, loss):
    """The negative case: loss short of the dead-loss line leaves the old ranking alone."""
    better = _leg("z-better", loss_pct=loss, rtt_ms=20.0, effective_weight=90)
    worse = _leg("a-worse", rtt_ms=300.0, effective_weight=10)
    assert policy.select_primary([worse, better], mode, policy=pol) == "z-better"


def test_an_evicted_leg_is_never_chosen_even_alone():
    assert policy.select_primary([_leg("a", evicted=True)], BondMode.PREFER) is None


def test_a_flawed_leg_is_still_used_when_it_is_all_there_is():
    assert policy.select_primary([_leg("a", on_probation=True)], BondMode.PREFER) == "a"


def test_sticky_primary_still_holds_between_two_clean_legs():
    pol = PolicyConfig(mode=BondMode.PREFER, sticky_primary_ms=60_000)
    cur = _leg("a-cur", rtt_ms=60.0)
    best = _leg("z-best", rtt_ms=50.0)
    assert policy.select_primary([cur, best], pol.mode, current="a-cur", policy=pol) == "a-cur"


# ----------------------------------------------------- status and verdict
def test_an_evicted_leg_publishes_out_of_bond_and_the_flag(tmp_path, monkeypatch):
    a = _agent(tmp_path)
    leg = a.paths[0]
    leg.evicted = True
    leg.evicted_since_ms = 1_700_000_000_000
    pid = a._allocate_transport_pid("dead")
    a._transport_links.add(pid)

    class _Hears:
        def link_rx_age_s(self, _pid):
            return 1.0

        def link_bytes(self):
            return {}

        def stats_dict(self):
            return {}

    a._transport = _Hears()
    monkeypatch.setattr(agent_mod.net, "wg_peer_endpoint", lambda _i: None)
    monkeypatch.setattr(agent_mod.net, "wan_gateways", lambda: {})
    row = a._path_status(leg)
    assert row["in_bond"] is False
    assert row["activity"] == "out"
    assert row["evicted"] is True
    assert row["evicted_since_ms"] == 1_700_000_000_000


def test_telemetry_carries_the_evicted_flag():
    from zippie import telemetry as tel

    def flag(evicted):
        samples = tel._path_samples(
            {"name": "dead", "evicted": evicted}, "aggregate", "steady", membership_known=True
        )
        return {n: v for n, v, _t in samples}["path.evicted"]

    assert flag(True) == 1
    assert flag(False) == 0
