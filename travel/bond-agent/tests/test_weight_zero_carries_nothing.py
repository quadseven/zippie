"""A leg at weight 0 must carry NO DATA.

THE OUTAGE THIS COMES FROM (2026-08-05). Two companion legs pointed at phones
that were not running the relay app. The policy layer had them at weight 0 -
"healthy, held out of bond until proven" - and they carried traffic anyway,
because selection filtered on health and ignored weight, and DUPLICATE mode
returned every healthy path regardless. A third of all traffic was copied onto
legs that dropped it. Home NACKed the gaps until retransmits drowned the one
real uplink, and from the car it read as "connected, no internet".
"""

from __future__ import annotations

import pytest

from zippie.datapath import PathState, Scheduler, SendMode


def _sched(*specs) -> Scheduler:
    s = Scheduler()
    for pid, weight in specs:
        s.add_path(PathState(pid, f"leg{pid}", weight=weight))
    return s


def test_duplicate_never_copies_onto_a_held_out_leg():
    """The mode that caused the outage: DUPLICATE ignored weight entirely."""
    s = _sched((1, 100), (2, 0), (3, 0))
    got = s.select(SendMode.DUPLICATE)
    assert got == [1], (
        f"duplicate selected {got}; legs at weight 0 were held out of the bond "
        "and every packet sent to them is lost"
    )


def test_spray_never_chooses_a_held_out_leg():
    s = _sched((1, 100), (2, 0))
    for _ in range(200):
        assert s.select(SendMode.SPRAY) == [1], "a weight-0 leg was sprayed onto"


def test_single_never_chooses_a_held_out_leg():
    s = _sched((1, 100), (2, 0))
    assert s.select(SendMode.SINGLE) == [1]


def test_all_weights_zero_still_selects_something():
    """THE BOOTSTRAP CASE. Before anything has proven itself every leg is at
    weight 0, and refusing to send would deadlock: weight comes from probing,
    and probing needs traffic to flow. Falling back to all healthy legs is what
    lets a leg earn its weight."""
    s = _sched((1, 0), (2, 0))
    assert s.select(SendMode.DUPLICATE) == [1, 2], (
        "nothing was selected while every leg was at weight 0; the bond can never bootstrap"
    )
    assert s.select(SendMode.SPRAY), "spray selected nothing during bootstrap"


def test_an_unhealthy_leg_is_still_excluded():
    """Weight gating must not accidentally re-admit a leg marked unhealthy."""
    s = _sched((1, 100), (2, 100))
    s.set_healthy(2, False)
    assert s.select(SendMode.DUPLICATE) == [1]


def test_a_recovered_leg_can_be_readmitted():
    """Weight 0 must not be absorbing - the policy raises it again once the
    leg proves itself, and selection must honour that immediately."""
    s = _sched((1, 100), (2, 0))
    assert s.select(SendMode.DUPLICATE) == [1]
    s.set_weight(2, 50)
    assert s.select(SendMode.DUPLICATE) == [1, 2], (
        "a leg restored to positive weight was still excluded"
    )


def test_zero_weight_fallback_does_not_build_credit_debt():
    """Zero-weight fallback must not accumulate negative credit debt that starves
    a leg once its weight is restored."""
    s = Scheduler()
    s.add_path(PathState(0, "eth0", weight=0, healthy=True))
    for _ in range(1000):
        assert s.select(SendMode.SPRAY) == [0]
    assert s._credit[0] == pytest.approx(0.0)

    s.set_weight(0, 100)
    s.add_path(PathState(1, "phone", weight=10, healthy=True))
    # 100 / (100 + 10) * 500 ~= 454.5 on leg 0, ~45.5 on leg 1.
    picks = [s.select(SendMode.SPRAY)[0] for _ in range(500)]
    assert picks.count(0) >= 440
    assert picks.count(1) <= 60


def test_zero_weight_fallback_alternates_and_keeps_credits_bounded():
    """Multiple zero-weight healthy legs alternate round-robin with bounded,
    zero-sum credit."""
    s = _sched((0, 0), (1, 0))
    picks = []
    max_abs_credit = 0.0
    for _ in range(30):
        picks.append(s.select(SendMode.SPRAY)[0])
        max_abs_credit = max(max_abs_credit, *(abs(v) for v in s._credit.values()))
    assert picks == [0, 1] * 15
    assert max_abs_credit <= 1.0
    assert sum(s._credit.values()) == pytest.approx(0.0)
