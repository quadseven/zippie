"""The adaptive cake rate's own arithmetic, with no agent and no OS (#41).

`shaper.py` turns per-leg rx_bps/tx_bps into a bond-wide cake rate. These
tests pin its two load-bearing properties directly: a RISE in observed
throughput is proof and is trusted at once, while a FALL only means "no
traffic right now" and must not collapse the estimate before `decay_s` has
actually passed - an idle bond shaping itself down to nothing would throttle
the very next burst on a link that was never actually limited. Since #756 only
a queue on the leg itself lets the estimate fall at all.

`ShaperRateController` is tested separately for the debounce (hysteresis) and
floor behaviour agent.py depends on to avoid re-applying on every tick's
throughput noise.
"""

from __future__ import annotations

import math

import pytest
from zippie.shaper import LegCapacityEstimator, ShaperRateController, _changed_enough


# --------------------------------------------------------- LegCapacityEstimator
def test_a_rise_is_trusted_at_once_no_ramp_up():
    est = LegCapacityEstimator(decay_s=300.0)
    est.observe(rx_bps=1_000_000.0, tx_bps=200_000.0, now=0.0)
    assert est.download_bps == 1_000_000.0
    assert est.upload_bps == 200_000.0
    # A further rise, one second later, is also immediate - no smoothing.
    est.observe(rx_bps=5_000_000.0, tx_bps=200_000.0, now=1.0)
    assert est.download_bps == 5_000_000.0


def test_capacity_does_not_collapse_the_moment_traffic_pauses():
    """THE ONE THAT MATTERS. A finished download is not proof the link got
    slower. A short pause (5s against a 300s decay) must leave the estimate
    close to the peak, not anywhere near the new observed value of zero."""
    est = LegCapacityEstimator(decay_s=300.0)
    est.observe(rx_bps=10_000_000.0, tx_bps=0.0, now=0.0)
    est.observe(rx_bps=0.0, tx_bps=0.0, now=5.0)
    assert est.download_bps > 9_000_000.0, (
        f"a 5s pause against a 300s decay dropped the estimate to "
        f"{est.download_bps}, which reads as capacity vanishing"
    )


def test_capacity_decays_toward_observed_while_a_queue_stands():
    """The other half: capacity measured on a different road must not linger
    on a leg that shows a queue. After several decay constants the estimate
    must be close to what is actually being observed now."""
    est = LegCapacityEstimator(decay_s=60.0)
    est.observe(rx_bps=8_000_000.0, tx_bps=0.0, now=0.0)
    est.observe(rx_bps=0.0, tx_bps=0.0, now=600.0, queued=True)  # 10 decay constants
    assert est.download_bps < 8_000_000.0 * math.exp(-9), (
        f"ten decay constants with a queue left {est.download_bps}, barely decayed at all"
    )


def test_decay_is_exponential_not_linear_at_one_time_constant():
    """Pin the actual curve, not just its two ends: at exactly one decay
    constant the estimate must be within floating tolerance of peak * e^-1,
    the textbook value - a linear ramp would read very differently here."""
    est = LegCapacityEstimator(decay_s=100.0)
    est.observe(rx_bps=1_000_000.0, tx_bps=0.0, now=0.0)
    est.observe(rx_bps=0.0, tx_bps=0.0, now=100.0, queued=True)
    expected = 1_000_000.0 * math.exp(-1)
    assert abs(est.download_bps - expected) < 1.0, est.download_bps


def test_zero_or_negative_decay_disables_decay_entirely():
    """Read literally, `decay_s <= 0` has no time constant to decay over, so
    the estimate must track what is observed THIS pass exactly, immediately -
    the least-adaptive-in-the-generous-direction reading, same rule every
    other zero-or-negative knob in this codebase follows."""
    est = LegCapacityEstimator(decay_s=0.0)
    est.observe(rx_bps=10_000_000.0, tx_bps=0.0, now=0.0)
    est.observe(rx_bps=0.0, tx_bps=0.0, now=1.0, queued=True)
    assert est.download_bps == 0.0, (
        "decay_s<=0 must follow observed throughput at once, not hold a peak"
    )


def test_never_observed_starts_at_zero_not_a_fabricated_capacity():
    est = LegCapacityEstimator()
    assert est.download_bps == 0.0
    assert est.upload_bps == 0.0


def test_first_observation_has_no_elapsed_time_to_decay_over():
    """The very first call has no previous timestamp - it must not divide by
    a nonexistent elapsed span or otherwise misbehave on a leg's first pass."""
    est = LegCapacityEstimator(decay_s=300.0)
    est.observe(rx_bps=2_000_000.0, tx_bps=1_000_000.0, now=123.0)
    assert est.download_bps == 2_000_000.0
    assert est.upload_bps == 1_000_000.0


def test_none_observed_reads_as_zero_not_an_error():
    est = LegCapacityEstimator(decay_s=300.0)
    est.observe(rx_bps=1_000_000.0, tx_bps=1_000_000.0, now=0.0)
    est.observe(rx_bps=None, tx_bps=None, now=0.0)  # same tick: no elapsed time
    assert est.download_bps == 1_000_000.0, "a None reading should not have registered as a fall"


# ------------------------------------------------------------ _changed_enough
def test_changed_enough_is_a_percentage_of_the_previous_value():
    assert _changed_enough(1000.0, 1190.0, hysteresis_pct=20.0) is False
    assert _changed_enough(1000.0, 1210.0, hysteresis_pct=20.0) is True
    assert _changed_enough(1000.0, 790.0, hysteresis_pct=20.0) is True  # falls count too


def test_changed_enough_from_zero_treats_any_positive_candidate_as_a_change():
    assert _changed_enough(0.0, 1.0, hysteresis_pct=20.0) is True
    assert _changed_enough(0.0, 0.0, hysteresis_pct=20.0) is False


# --------------------------------------------------------- ShaperRateController
def test_first_update_always_returns_a_target():
    ctl = ShaperRateController(capacity_fraction=1.0, min_download_kbit=0.0, min_upload_kbit=0.0)
    result = ctl.update({"leg0": (5_000_000.0, 1_000_000.0)}, now=0.0)
    assert result is not None
    down_kbit, up_kbit = result
    assert down_kbit == 5_000.0
    assert up_kbit == 1_000.0


def test_target_is_a_fraction_of_summed_capacity_across_carrying_legs():
    ctl = ShaperRateController(capacity_fraction=0.5, min_download_kbit=0.0, min_upload_kbit=0.0)
    down_kbit, up_kbit = ctl.update(
        {"leg0": (4_000_000.0, 1_000_000.0), "leg1": (2_000_000.0, 1_000_000.0)},
        now=0.0,
    )
    assert down_kbit == (4_000_000.0 + 2_000_000.0) * 0.5 / 1000.0
    assert up_kbit == (1_000_000.0 + 1_000_000.0) * 0.5 / 1000.0


def test_a_small_change_within_the_hysteresis_band_is_suppressed():
    ctl = ShaperRateController(
        capacity_fraction=1.0, min_download_kbit=0.0, min_upload_kbit=0.0, hysteresis_pct=20.0
    )
    ctl.update({"leg0": (10_000_000.0, 1_000_000.0)}, now=0.0)
    # A rise from 10 to 11 Mbit is 10% - inside the 20% band.
    result = ctl.update({"leg0": (11_000_000.0, 1_000_000.0)}, now=1.0)
    assert result is None, "a 10% move inside a 20% band re-applied anyway"


def test_a_change_past_the_hysteresis_band_is_applied():
    ctl = ShaperRateController(
        capacity_fraction=1.0, min_download_kbit=0.0, min_upload_kbit=0.0, hysteresis_pct=20.0
    )
    ctl.update({"leg0": (10_000_000.0, 1_000_000.0)}, now=0.0)
    result = ctl.update({"leg0": (15_000_000.0, 1_000_000.0)}, now=1.0)
    assert result is not None, "a 50% move past a 20% band was suppressed"
    assert result[0] == 15_000.0


def test_membership_change_forces_a_reapply_within_the_band():
    """Re-apply on leg join/leave, not only on a sustained change (#41's own
    words) - a new leg joining must count immediately even if the AGGREGATE
    total happens to move by less than the hysteresis band."""
    ctl = ShaperRateController(
        capacity_fraction=1.0, min_download_kbit=0.0, min_upload_kbit=0.0, hysteresis_pct=99.0
    )
    ctl.update({"leg0": (10_000_000.0, 1_000_000.0)}, now=0.0)
    # Same total, but leg1 replaces leg0 - a 99% band would otherwise suppress this.
    result = ctl.update({"leg1": (10_000_000.0, 1_000_000.0)}, now=1.0)
    assert result is not None, "a membership change was suppressed by the hysteresis band"


def test_floors_hold_even_when_every_leg_is_silent():
    ctl = ShaperRateController(
        capacity_fraction=0.85, min_download_kbit=1000.0, min_upload_kbit=500.0
    )
    down_kbit, up_kbit = ctl.update({"leg0": (0.0, 0.0)}, now=0.0)
    assert down_kbit == 1000.0
    assert up_kbit == 500.0


def test_an_out_of_range_fraction_clamps_to_the_reasoned_default_not_to_one():
    for bad in (0.0, -1.0, 1.5, 100.0):
        ctl = ShaperRateController(capacity_fraction=bad)
        assert ctl.capacity_fraction == 0.85, bad


def test_force_reapply_makes_the_next_update_ignore_the_band():
    ctl = ShaperRateController(
        capacity_fraction=1.0, min_download_kbit=0.0, min_upload_kbit=0.0, hysteresis_pct=99.0
    )
    ctl.update({"leg0": (10_000_000.0, 1_000_000.0)}, now=0.0)
    assert ctl.update({"leg0": (10_100_000.0, 1_000_000.0)}, now=1.0) is None
    ctl.force_reapply()
    result = ctl.update({"leg0": (10_100_000.0, 1_000_000.0)}, now=2.0)
    assert result is not None, "force_reapply did not clear the debounce state"


def test_a_leg_that_leaves_the_bond_stops_counting_toward_the_total():
    ctl = ShaperRateController(
        capacity_fraction=1.0, min_download_kbit=0.0, min_upload_kbit=0.0, hysteresis_pct=0.0
    )
    ctl.update({"leg0": (10_000_000.0, 0.0), "leg1": (5_000_000.0, 0.0)}, now=0.0)
    down_kbit, _ = ctl.update({"leg0": (10_000_000.0, 0.0)}, now=1.0)
    assert down_kbit == 10_000.0, "a leg that left the bond still counted toward capacity"


def test_a_legs_own_peak_survives_a_brief_absence_from_the_bond():
    """A leg's estimator persists across membership changes - it left the
    bond, it did not un-prove what it already showed it can carry."""
    ctl = ShaperRateController(
        capacity_fraction=1.0,
        min_download_kbit=0.0,
        min_upload_kbit=0.0,
        hysteresis_pct=0.0,
        decay_s=300.0,
    )
    ctl.update({"leg0": (10_000_000.0, 0.0)}, now=0.0)
    ctl.update({}, now=1.0)  # leg0 briefly out of the bond
    down_kbit, _ = ctl.update({"leg0": (0.0, 0.0)}, now=2.0)  # rejoins, quiet so far
    assert down_kbit > 9_000_000.0 / 1000.0, (
        "a leg's proven capacity was forgotten across a brief absence"
    )


# ------------------------------------------------- learning the link (#756)
class Link:
    """One leg behind the real controller, one pass a second.

    Traffic is offered at `slack` times the shaped rate, up to the demand. What
    exceeds the link stands in its queue, which adds to the round trip and
    holds at most `QUEUE_S` of traffic. The round trips are those of the
    satellite leg on 2026-12-26: 28 ms at rest, 55 ms under load.
    """

    REST_MS = 28.0
    QUEUE_S = 0.2

    def __init__(self, mbit, *, slack=1.0):
        self.mbit, self.slack = mbit, slack
        self.ctl = ShaperRateController()
        self.now = 0.0
        self.queued_mbit = 0.0
        self.shaped_mbit = 1.0
        self.rates = []

    def run(self, seconds, demand_mbit=1000.0):
        for _ in range(seconds):
            offered = min(demand_mbit, self.shaped_mbit * self.slack) + self.queued_mbit
            carried = min(self.mbit, offered)
            self.queued_mbit = min(offered - carried, self.mbit * self.QUEUE_S)
            rtt = self.REST_MS + 1000.0 * self.queued_mbit / self.mbit
            self.now += 1.0
            result = self.ctl.update(
                {"leg0": (carried * 1e6, carried * 2e4)}, now=self.now, rtts={"leg0": rtt}
            )
            if result is not None:
                self.shaped_mbit = result[0] / 1000.0
            self.rates.append(self.shaped_mbit)
        return self.shaped_mbit


@pytest.mark.parametrize("slack", [1.0, 1.3])
@pytest.mark.parametrize("seen_mbit", [0.0, 8.0])
def test_rate_climbs_to_a_faster_link(slack, seen_mbit):
    """25 Mbit/s and the 60 seconds are the ticket's (#756)."""
    link = Link(25.0, slack=slack)
    if seen_mbit:
        link.ctl.update({"leg0": (seen_mbit * 1e6, 0.0)}, now=0.0, rtts={"leg0": Link.REST_MS})
        link.shaped_mbit = seen_mbit * 0.85
    link.run(60)
    assert max(link.rates) >= 20.0
    # And it stays: a rate that is above the link controls no queue.
    link.run(240)
    late = sorted(link.rates[60:])
    assert late[len(late) // 10] >= 20.0
    assert late[len(late) // 2] <= 25.0


def seconds_held_below(link, mbit, seconds=18):
    """How many of the next seconds a download gets less than `mbit`."""
    held = 0
    for _ in range(seconds):
        held += link.shaped_mbit < mbit
        link.run(1)
    return held


@pytest.mark.parametrize("quiet_s", [0, 30])
@pytest.mark.parametrize("mbit", [8.0, 25.0, 37.0, 50.0])
def test_a_download_after_a_restart_is_not_held_back(mbit, quiet_s):
    """The 3 seconds, the 37 Mbit/s and the 18 seconds are the ticket's (#767):
    from the floor in steps of a quarter the rate was 4 Mbit/s after 18 seconds."""
    link = Link(mbit)
    link.run(quiet_s, demand_mbit=0.0)
    assert seconds_held_below(link, mbit * 0.8) <= 3


@pytest.mark.parametrize("mbit", [8.0, 25.0, 37.0, 50.0])
def test_the_fast_start_ends_at_the_first_queue(mbit):
    """The first steps go past the link on purpose. The first queue says what
    the link carries, and from then on the rate must control that queue: not
    after the minute or more in which a guess would fade away."""
    link = Link(mbit)
    link.run(12)
    assert link.rates[-1] <= mbit
    link.run(240)
    # The bounds are those of test_rate_climbs_to_a_faster_link.
    late = sorted(link.rates[20:])
    assert late[len(late) // 10] >= mbit * 0.8
    assert late[len(late) // 2] <= mbit


def test_the_first_queue_ends_the_guesses_of_the_other_legs_too():
    """The bond has one rate for all legs. A quiet leg never shows a queue, and
    its guess would keep that rate far above what the full leg carries."""
    ctl = ShaperRateController()
    rate = 1.0
    for second in range(12):
        full, quiet = min(37.0, rate * 0.9), min(2.0, rate * 0.1)
        rtt = 28.0 if full < 37.0 else 120.0
        result = ctl.update(
            {"full": (full * 1e6, 0.0), "quiet": (quiet * 1e6, 0.0)},
            now=float(second),
            rtts={"full": rtt, "quiet": 40.0},
        )
        rate = result[0] / 1000.0 if result else rate
    # 37 and 2 Mbit/s is what the two legs carried.
    assert rate <= 39.0


def slow_answers(link, seconds, carried_mbit=0.0):
    """The round trip is long for a while, and the leg carries next to nothing."""
    for _ in range(seconds):
        link.now += 1.0
        result = link.ctl.update(
            {"leg0": (carried_mbit * 1e6, 0.0)}, now=link.now, rtts={"leg0": 120.0}
        )
        if result is not None:
            link.shaped_mbit = result[0] / 1000.0


def test_slow_answers_without_load_do_not_end_the_fast_start():
    """Nothing filled the leg, so its slow answers say nothing about what it
    carries. On a phone or satellite leg that is an ordinary minute."""
    link = Link(37.0)
    link.run(10, demand_mbit=0.0)
    slow_answers(link, 5)
    link.run(5, demand_mbit=0.0)
    assert seconds_held_below(link, 37.0 * 0.8, seconds=60) <= 3


@pytest.mark.parametrize("carried_mbit", [0.0, 2.0])
def test_a_carried_rate_outlives_slow_answers_after_the_fast_start(carried_mbit):
    """The estimate was a guess above 30 Mbit/s, but 30 was really carried."""
    link = Link(37.0)
    link.run(30, demand_mbit=30.0)
    slow_answers(link, 5, carried_mbit)
    assert link.shaped_mbit >= 30.0 * 0.85 * 0.8
    link.run(5, demand_mbit=0.0)
    assert seconds_held_below(link, 30.0 * 0.85 * 0.8, seconds=60) == 0


def test_a_leg_that_is_away_at_the_first_queue_keeps_no_guess():
    ctl = ShaperRateController()
    rate, now = 1.0, 0.0

    def step(legs, rtt):
        nonlocal rate, now
        now += 1.0
        carried = {name: (mbit * 1e6, 0.0) for name, mbit in legs.items()}
        result = ctl.update(carried, now=now, rtts=dict.fromkeys(legs, rtt))
        rate = result[0] / 1000.0 if result else rate

    for _ in range(3):
        step({"a": rate * 0.5, "b": rate * 0.5}, 28.0)
    for _ in range(4):
        step({"a": 5.0}, 120.0)
    step({"a": 5.0, "b": 1.0}, 28.0)
    carried_by_b = max(1.0, 8.0 * 0.85 * 0.5 * 8.0)
    assert rate <= 5.0 + carried_by_b


def test_the_queue_of_an_upload_does_not_end_the_start_of_the_download():
    link = Link(37.0)
    for _ in range(6):
        link.now += 1.0
        link.ctl.update({"leg0": (1e4, 5e6)}, now=link.now, rtts={"leg0": 28.0})
    for _ in range(4):
        link.now += 1.0
        link.ctl.update({"leg0": (1e4, 5e6)}, now=link.now, rtts={"leg0": 120.0})
    link.shaped_mbit = link.ctl._last_applied[0] / 1000.0
    link.run(2, demand_mbit=0.0)
    assert seconds_held_below(link, 37.0 * 0.8) <= 3


def test_a_measured_rate_is_not_dropped_by_the_first_queue():
    """Only a guess is dropped at once. What the leg really carried falls with
    the time constant, because another user may fill the link for a moment."""
    ctl = ShaperRateController()
    ctl.update({"leg0": (49e6, 1e6)}, now=0.0, rtts={"leg0": 28.0})
    for second in range(1, 4):
        ctl.update({"leg0": (5e6, 1e5)}, now=float(second), rtts={"leg0": 100.0})
    assert ctl._legs["leg0"].download_bps > 45e6


def test_idle_time_keeps_the_rate():
    link = Link(60.0)
    link.ctl.update({"leg0": (49e6, 1e6)}, now=0.0, rtts={"leg0": Link.REST_MS})
    link.shaped_mbit = before = 49.0 * 0.85
    assert link.run(20 * 60, demand_mbit=0.0) == before


def test_light_traffic_neither_raises_nor_lowers_the_rate():
    link = Link(60.0)
    link.ctl.update({"leg0": (49e6, 1e6)}, now=0.0, rtts={"leg0": Link.REST_MS})
    link.shaped_mbit = before = 49.0 * 0.85
    assert link.run(20 * 60, demand_mbit=3.0) == before


def test_rate_falls_when_a_busy_link_slows():
    link = Link(50.0)
    link.run(120)
    assert link.shaped_mbit >= 40.0
    link.mbit = 6.0
    link.run(120)
    # The middle of the last half minute: a step up may be under way at its end.
    assert sorted(link.rates[-30:])[15] <= 6.0


def test_one_slow_probe_does_not_lower_the_rate():
    ctl = ShaperRateController()
    ctl.update({"leg0": (49e6, 1e6)}, now=0.0, rtts={"leg0": 28.0})
    for second in range(1, 200):
        rtt = 300.0 if second % 10 == 0 else 28.0
        assert ctl.update({"leg0": (1e6, 1e5)}, now=float(second), rtts={"leg0": rtt}) is None


def test_without_a_round_trip_the_rate_is_not_raised_by_guess():
    ctl = ShaperRateController(min_upload_kbit=0.0)
    down, _ = ctl.update({"leg0": (8e6, 0.0)}, now=0.0)
    for second in range(1, 120):
        assert ctl.update({"leg0": (down * 1e3, 0.0)}, now=float(second)) is None


def test_a_full_download_does_not_lower_the_upload_rate():
    """The round trip cannot say which way the queue is. The small stream of
    answers to a download did not cause it."""
    ctl = ShaperRateController()
    ctl.update({"leg0": (40e6, 10e6)}, now=0.0, rtts={"leg0": 28.0})
    for second in range(1, 60):
        ctl.update({"leg0": (20e6, 0.4e6)}, now=float(second), rtts={"leg0": 100.0})
    assert ctl._legs["leg0"].upload_bps == 10e6
    assert ctl._legs["leg0"].download_bps < 30e6


def test_the_upload_leaves_room_for_the_answers_to_a_download():
    """Seen on a router on 2026-12-26: 42 Mbit/s down and 500 kbit/s up, right
    after the start (#763). One answer of 80 bytes, with its list of gaps, for
    each packet of 1263 bytes needs 6.3 percent of the download."""
    ctl = ShaperRateController()
    down, up = ctl.update({"leg0": (50e6, 0.0)}, now=0.0, rtts={"leg0": 28.0})
    assert down == 42_500.0
    assert up >= down * 80 / 1263


def test_a_real_upload_is_still_shaped_to_what_the_link_carries():
    ctl = ShaperRateController()
    _, up = ctl.update({"leg0": (20e6, 10e6)}, now=0.0, rtts={"leg0": 28.0})
    assert up == 8_500.0
