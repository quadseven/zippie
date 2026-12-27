"""#62: reorder/retransmit windows that widen under real impairment evidence
and narrow back once the evidence says it is safe.

Pure unit tests against `AdaptiveRecovery` itself - no sockets, no Transport,
a hand-cranked clock - because the property under test is a state machine
(when does the deadline move, by how much, bounded by what) and that is
answerable without a bond. `tests/test_adaptive_recovery_loopback.py` proves
the same mechanism wired into a real Transport pair over real impaired
sockets; this file proves the mechanism itself.
"""

from __future__ import annotations

import pytest

from zippie.transport import (
    ADAPT_RTT_HEADROOM,
    ADAPT_STEP_MS,
    ADAPT_SUSTAINED_HEALTHY_EVALS,
    NACK_MAX_DELAY_FRACTION,
    AdaptiveRecovery,
)


class _Clock:
    def __init__(self) -> None:
        self.t = 1000.0

    def __call__(self) -> float:
        return self.t

    def advance(self, s: float) -> None:
        self.t += s


def _make(
    baseline_ms=250, hold_margin_ms=150, nack_delay_ms=60, **kw
) -> tuple[AdaptiveRecovery, _Clock]:
    clock = _Clock()
    ar = AdaptiveRecovery(
        baseline_deadline_ms=baseline_ms,
        hold_margin_ms=hold_margin_ms,
        nack_delay_ms=nack_delay_ms,
        _clock=clock,
        **kw,
    )
    return ar, clock


class _Driver:
    """Tracks the cumulative count of late packets across calls and consumes
    the special first-eval priming call at construction, so every `healthy`/
    `impaired` call afterwards is a genuine evaluation against a known
    baseline rather than accidentally re-triggering the "nothing to diff
    against yet" case `maybe_adapt` handles on its very first call ever.
    """

    def __init__(self, ar: AdaptiveRecovery, clock: _Clock) -> None:
        self.ar = ar
        self.clock = clock
        self.late_total = 0
        self.clock.advance(1.5)
        primed = self.ar.maybe_adapt(late_total=0, worst_rtt_ms=1.0)
        assert not primed, "the priming call itself must never report a change"

    def healthy(self, *, n: int = 1) -> bool:
        changed = False
        for _ in range(n):
            self.clock.advance(1.5)
            changed = self.ar.maybe_adapt(
                late_total=self.late_total,
                worst_rtt_ms=1.0,
            )
        return changed

    def impaired(self, *, late: int = 1, n: int = 1) -> bool:
        changed = False
        for _ in range(n):
            self.clock.advance(1.5)
            self.late_total += late
            changed = self.ar.maybe_adapt(
                late_total=self.late_total,
                worst_rtt_ms=1.0,
            )
        return changed


def _driven(baseline_ms=250, hold_margin_ms=150, nack_delay_ms=60, **kw) -> _Driver:
    ar, clock = _make(
        baseline_ms=baseline_ms, hold_margin_ms=hold_margin_ms, nack_delay_ms=nack_delay_ms, **kw
    )
    return _Driver(ar, clock)


class TestHealthyPathIsUntouched:
    """Acceptance criterion: default clean-path behaviour must not regress."""

    def test_a_healthy_bond_never_moves_the_deadline(self):
        d = _driven()
        for _ in range(50):
            changed = d.healthy()
            assert not changed
        assert d.ar.deadline_ms == 250
        assert d.ar.stats.increases == 0
        assert d.ar.stats.decreases == 0

    def test_the_first_evaluation_ever_never_counts_startup_counters_as_a_burst(self):
        """Cumulative counters may already be nonzero the first time
        maybe_adapt is EVER called (the caller passes Transport's real,
        possibly long-lived stats objects). That very first call has
        nothing to diff against and must establish a baseline rather than
        reading whatever total already existed as a burst that just
        happened - this is the raw, unprimed case _Driver's own
        constructor exercises for every other test in this file."""
        ar, clock = _make()
        clock.advance(1.5)
        changed = ar.maybe_adapt(late_total=9999, worst_rtt_ms=1.0)
        assert not changed
        assert ar.deadline_ms == 250


class TestWidening:
    def test_a_packet_that_came_too_late_widens_the_deadline(self):
        d = _driven()
        changed = d.impaired()
        assert changed
        assert d.ar.deadline_ms == 250 + ADAPT_STEP_MS
        assert d.ar.stats.increases == 1

    def test_rtt_pressure_alone_widens_ahead_of_any_loss(self):
        """The preemptive half of the design: a leg's RTT climbing toward the
        deadline is itself impairment evidence, even with no late
        packet - the point is to widen before packets are
        actually abandoned, not only after."""
        d = _driven(baseline_ms=100)
        changed = d.ar.maybe_adapt(
            late_total=0,
            worst_rtt_ms=100 * ADAPT_RTT_HEADROOM + 1,
        )
        assert not changed, "rate-limited: this call is inside the first window"
        d.clock.advance(1.5)
        changed = d.ar.maybe_adapt(
            late_total=0,
            worst_rtt_ms=100 * ADAPT_RTT_HEADROOM + 1,
        )
        assert changed
        assert d.ar.deadline_ms == 100 + ADAPT_STEP_MS

    def test_widening_never_exceeds_the_explicit_ceiling(self):
        d = _driven(baseline_ms=250, max_deadline_ms=300)
        for _ in range(20):
            d.impaired()
        assert d.ar.deadline_ms == 300
        assert d.ar.stats.increases == 1, "one step from 250 to the 300 ceiling"

    def test_default_ceiling_is_a_bounded_multiple_of_baseline(self):
        ar, _ = _make(baseline_ms=250)
        assert ar.max_deadline_ms == 1000  # min(4*250, 1000)
        ar2, _ = _make(baseline_ms=10)
        assert ar2.max_deadline_ms == 40  # min(4*10, 1000), well under the hard cap

    def test_an_explicit_zero_ceiling_is_rejected_not_silently_defaulted(self):
        """A truthy check on max_deadline_ms would read 0 as "not set" and
        silently substitute the computed default - the caller's explicit
        value would vanish with no error. Grug Elder, PR #105."""
        with pytest.raises(ValueError):
            _make(baseline_ms=250, max_deadline_ms=0)

    def test_a_ceiling_at_or_below_baseline_is_rejected(self):
        """Below baseline: widening could never reach it (deadline_ms starts
        at baseline). Silently accepting it would leave adaptive recovery
        permanently inert with no signal that anything is wrong."""
        with pytest.raises(ValueError):
            _make(baseline_ms=250, max_deadline_ms=250)
        with pytest.raises(ValueError):
            _make(baseline_ms=250, max_deadline_ms=-50)


class TestHysteresis:
    """Acceptance criterion: recovery timing returns toward baseline only
    after SUSTAINED healthy evidence, not the first good window after a bad
    one."""

    def test_one_good_window_after_widening_does_not_shrink_it(self):
        d = _driven()
        d.impaired()
        widened = d.ar.deadline_ms
        assert widened > 250
        changed = d.healthy(n=1)
        assert not changed
        assert d.ar.deadline_ms == widened

    def test_shrinks_only_after_the_full_sustained_streak(self):
        d = _driven()
        d.impaired()
        widened = d.ar.deadline_ms
        for i in range(ADAPT_SUSTAINED_HEALTHY_EVALS - 1):
            changed = d.healthy(n=1)
            assert not changed, f"shrank early on healthy window {i + 1}"
            assert d.ar.deadline_ms == widened
        changed = d.healthy(n=1)
        assert changed, "did not shrink after the full sustained-healthy streak"
        assert d.ar.deadline_ms == widened - ADAPT_STEP_MS

    def test_an_impaired_window_resets_the_healthy_streak(self):
        d = _driven()
        d.impaired()
        widened = d.ar.deadline_ms
        d.healthy(n=ADAPT_SUSTAINED_HEALTHY_EVALS - 1)
        assert d.ar.deadline_ms == widened, "must not have shrunk yet"
        d.impaired()
        assert d.ar.deadline_ms == widened + ADAPT_STEP_MS
        # The streak reset: one more healthy window is NOT enough on its own.
        changed = d.healthy(n=1)
        assert not changed

    def test_returns_exactly_to_baseline_and_goes_no_lower(self):
        d = _driven()
        d.impaired()
        d.impaired()
        assert d.ar.deadline_ms == 250 + 2 * ADAPT_STEP_MS
        # Enough sustained-healthy cycles to fully unwind both steps.
        steps_needed = 2
        for _ in range(steps_needed):
            d.healthy(n=ADAPT_SUSTAINED_HEALTHY_EVALS)
        assert d.ar.deadline_ms == 250
        # Further health must not push it below baseline.
        d.healthy(n=ADAPT_SUSTAINED_HEALTHY_EVALS * 2)
        assert d.ar.deadline_ms == 250
        assert d.ar.stats.decreases == steps_needed


class TestRateLimiting:
    def test_calls_within_one_interval_do_not_double_step(self):
        d = _driven()
        changed = d.impaired()
        assert changed
        # Same window, more late packets reported without advancing the
        # clock: must not evaluate again until the next interval, so a burst
        # within one window is one step, not one step per call.
        again = d.ar.maybe_adapt(
            late_total=d.late_total + 5,
            worst_rtt_ms=1.0,
        )
        assert not again
        assert d.ar.deadline_ms == 250 + ADAPT_STEP_MS


class TestDerivedValues:
    """hold_ms and the NACK ceiling are DERIVED from the one adaptive
    quantity, never adapted independently (#62's design constraint)."""

    def test_hold_ms_tracks_the_deadline_with_the_configured_margin(self):
        d = _driven(baseline_ms=250, hold_margin_ms=150)
        assert d.ar.hold_ms() == 400
        d.impaired()
        assert d.ar.hold_ms() == 250 + ADAPT_STEP_MS + 150

    def test_nack_ceiling_tracks_the_deadline_via_the_same_fraction_construction_uses(self):
        d = _driven(baseline_ms=250, nack_delay_ms=60)
        assert d.ar.nack_max_delay_ms() == int(250 * NACK_MAX_DELAY_FRACTION)
        d.impaired()
        assert d.ar.nack_max_delay_ms() == int(d.ar.deadline_ms * NACK_MAX_DELAY_FRACTION)

    def test_nack_ceiling_never_drops_below_nack_delay_ms_floor(self):
        ar, _ = _make(baseline_ms=10, nack_delay_ms=60)
        assert ar.nack_max_delay_ms() == 60


class _NullSocket:
    def sendto(self, data, _addr):
        return len(data)

    def setblocking(self, _flag):
        pass

    def setsockopt(self, *_a):
        pass

    def close(self):
        pass

    def fileno(self):
        return -1

    def getsockname(self):
        return ("127.0.0.1", 0)


class _NullSelector:
    def register(self, *_a, **_k):
        pass

    def unregister(self, *_a, **_k):
        pass

    def close(self):
        pass


class TestTickGating:
    def test_eval_due_and_explicit_now_skip_internal_clock_read(self):
        calls = 0

        def counting_clock() -> float:
            nonlocal calls
            calls += 1
            return 1000.0

        ar = AdaptiveRecovery(
            baseline_deadline_ms=250,
            hold_margin_ms=150,
            nack_delay_ms=60,
            _clock=counting_clock,
        )
        assert ar.eval_due(1000.0)
        assert not ar.maybe_adapt(late_total=0, worst_rtt_ms=1.0, now=1000.0)
        assert calls == 0
        assert not ar.eval_due(1000.5)
        assert ar.eval_due(1001.0)

    def test_transport_tick_skips_link_rtt_scan_between_eval_intervals(self, monkeypatch):
        from zippie.transport import LinkEndpoint, Transport

        clock = _Clock()
        tr = Transport(
            local_bind=("127.0.0.1", 0),
            socket_factory=lambda _dev, _bind: _NullSocket(),
            selector_factory=_NullSelector,
            _clock=clock,
        )
        for pid in (0, 1):
            tr.add_link(LinkEndpoint(pid, f"leg{pid}", None, ("127.0.0.1", 51820 + pid)))
            tr._link_rtt[pid] = 20.0 + pid * 10.0
            tr._link_rx[pid] = clock()
        tr.tick()  # primes first adaptive evaluation

        scans = 0
        real_worst = tr._worst_known_rtt_ms

        def counted_worst(now=None):
            nonlocal scans
            scans += 1
            return real_worst(now)

        monkeypatch.setattr(tr, "_worst_known_rtt_ms", counted_worst)
        for _ in range(10):
            clock.advance(0.05)
            tr.tick()
        assert scans == 0

        clock.advance(0.6)
        tr.tick()
        assert scans == 1
        tr.close()

    def test_transport_tick_widens_immediately_on_peer_rtt_without_link_rtt_scan(self, monkeypatch):
        import struct

        from zippie.datapath import FLAG_KEEPALIVE, Frame
        from zippie.transport import LinkEndpoint, Transport

        clock = _Clock()
        tr = Transport(
            local_bind=("127.0.0.1", 0),
            socket_factory=lambda _dev, _bind: _NullSocket(),
            selector_factory=_NullSelector,
            _clock=clock,
        )
        for pid in (0, 1):
            tr.add_link(LinkEndpoint(pid, f"leg{pid}", None, ("127.0.0.1", 51820 + pid)))
            tr._link_rtt[pid] = 20.0
            tr._link_rx[pid] = clock()
        tr.tick()  # primes first adaptive evaluation

        scans = 0
        real_worst = tr._worst_known_rtt_ms

        def counted_worst(now=None):
            nonlocal scans
            scans += 1
            return real_worst(now)

        monkeypatch.setattr(tr, "_worst_known_rtt_ms", counted_worst)
        clock.advance(0.1)
        tr._answer_control(
            Frame(seq=1, path_id=0, payload=struct.pack("!H", 10), flags=FLAG_KEEPALIVE),
            path_id=0,
        )
        tr._answer_control(
            Frame(seq=2, path_id=1, payload=struct.pack("!H", 260), flags=FLAG_KEEPALIVE),
            path_id=1,
        )
        tr.tick()
        assert tr._adaptive.deadline_ms == 450
        assert scans == 0
        tr.close()


class TestTheSpreadBetweenLegsLapses:
    """(550 + 20) / 0.6 = 950, (200 + 20) / 0.6 = 367. In steps of 50 ms per 5
    seconds, the way back from 950 to 250 would take 70 seconds."""

    def second(self, ar, clock, skew_ms=None, late=0) -> int:
        clock.advance(1.0)
        ar.maybe_adapt(late_total=late, worst_rtt_ms=1.0, peer_skew_ms=skew_ms)
        return ar.deadline_ms

    def test_one_slow_reading_is_forgotten_after_five_seconds(self):
        ar, clock = _make()
        assert [self.second(ar, clock, 550) for _ in range(2)] == [950, 950]
        assert [self.second(ar, clock, 40) for _ in range(5)] == [950, 950, 950, 950, 250]
        assert ar.stats.reorder_deadline_ms == 250

    def test_a_spread_that_comes_and_goes_is_held(self):
        ar, clock = _make()
        seen = {self.second(ar, clock, 40 if i % 4 else 200) for i in range(40)}
        assert seen == {367}

    def test_loss_keeps_its_own_widening_when_the_spread_lapses(self):
        ar, clock = _make()
        self.second(ar, clock)
        self.second(ar, clock, 200)
        assert self.second(ar, clock, 200, late=1) == 367 + ADAPT_STEP_MS
        self.second(ar, clock, late=2)
        after = [self.second(ar, clock, late=2) for _ in range(14)]
        assert after[3] == 250 + 2 * ADAPT_STEP_MS
        assert after[-1] == 250


class TestALostPacketIsNotALateOne:
    """Through the shipped Transport. Waiting longer brings back a packet that is
    late. It never brings back one that is lost, it only stalls the rest for longer."""

    def bond(self):
        from zippie.transport import Transport

        clock = _Clock()
        tr = Transport(
            local_bind=("127.0.0.1", 0),
            reorder_deadline_ms=250,
            socket_factory=lambda _dev, _bind: _NullSocket(),
            selector_factory=_NullSelector,
            _clock=clock,
        )
        self.arrive(tr, 0)
        clock.advance(1.0)
        tr.tick()  # sets the baseline of the counters
        return tr, clock

    def arrive(self, tr, seq) -> None:
        from zippie.datapath import Frame

        tr.reassembler.push(Frame(seq=seq, path_id=0, payload=b"x"))

    def lose(self, tr, clock, seq) -> None:
        """seq is missing and seq + 1 arrives, until the gap is given up."""
        self.arrive(tr, seq + 1)
        tr._note_gaps(seq + 1)
        for _ in range(21):
            clock.advance(0.05)
            tr.tick()

    def test_packets_that_never_arrive_leave_the_deadline_alone(self):
        tr, clock = self.bond()
        for seq in range(1, 41, 2):
            self.lose(tr, clock, seq)
        assert tr.reassembler.stats.gaps_abandoned == 20
        assert tr._adaptive.deadline_ms == 250
        tr.close()

    def test_one_that_arrives_after_all_widens_it(self):
        tr, clock = self.bond()
        self.lose(tr, clock, 1)
        self.arrive(tr, 1)
        assert tr.reassembler.stats.too_late_dropped == 1
        clock.advance(1.0)
        tr.tick()
        assert tr._adaptive.deadline_ms == 250 + ADAPT_STEP_MS
        tr.close()
