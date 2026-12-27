"""A new usage period begins only when the date is trusted (#842).

THE CHAIN OF EVENTS THIS COMES FROM: the router was counting August. For one
control tick the wall clock read a September date. `roll` trusted it, moved
the month's count to the previous period and started at zero with a September
anchor. The clock came back to August - and a stored period that lies in the
future is never rolled again by design, so the true count of the month stayed
hidden until September arrived. The bond judged a paid link's data limit by a
number that was too small, and the plan could be overspent without a trace.

The rule the ticket asks for: a new period begins only when the date is
TRUSTED - set by a time server, or the same date seen over several checks for
some minutes.

Time is frozen in every test here, as in test_usage_period.py: a moving clock
would flake on the exact edge these tests exist to cover.
"""

from __future__ import annotations

import json
import logging
from datetime import date

import pytest

from tests.test_usage_period import FakeClock, FrozenToday
from zippie.config import PathConfig, PathMatch
from zippie.models import PathRuntime
from zippie.store import DATE_TRUST_HOLD_S, DATE_TRUST_MIN_CHECKS, UsageStore
from zippie.usage_ledger import MemoryLinkCounters, UsageLedger


def _trusted(s: UsageStore, today: FrozenToday, clock: FakeClock, usage: dict) -> dict:
    """Hold the current date the way the real router does before trusting it.

    The date must be seen on DATE_TRUST_MIN_CHECKS checks spanning at least
    DATE_TRUST_HOLD_S of running time, so the helper takes one sighting, then
    gives the store more of them, spaced past the hold window. Each roll's
    return is fed back as the caller's counter, exactly as the ledger does on
    the tick after a boundary.
    """
    current = dict(usage)
    current = s.roll(current)
    clock.t += DATE_TRUST_HOLD_S + 1.0
    for _ in range(DATE_TRUST_MIN_CHECKS):
        current = s.roll(current)
    return current


def _spaced(s: UsageStore, clock: FakeClock, usage: dict, checks: int) -> dict:
    """Sightings of a JUST-CHANGED date, spaced so the hold can complete."""
    current = dict(usage)
    for _ in range(checks):
        clock.t += DATE_TRUST_HOLD_S / DATE_TRUST_MIN_CHECKS + 0.1
        current = s.roll(current)
    return current


def test_a_date_ahead_for_one_check_does_not_begin_a_new_period(tmp_path):
    """THE TICKET'S OWN CHAIN: one tick ahead, then the clock comes back."""
    today = FrozenToday(date(2026, 8, 10))
    clock = FakeClock()
    s = UsageStore(tmp_path, clock=clock, today=today)
    _trusted(s, today, clock, {"hotspot": 4.355})
    assert s.periods["hotspot"].period_start == "2026-08-01"

    # One control tick reads a date in September.
    today.day = date(2026, 9, 5)
    assert s.roll({"hotspot": 4.355}) == {"hotspot": 4.355}, (
        "a date ahead for one check moved the count out of the running month"
    )
    assert s.periods["hotspot"].period_start == "2026-08-01"
    assert s.periods["hotspot"].previous_usage_gb == 0.0

    # The clock is right again, and the date holds. Counting continues in
    # August, in the same period, with nothing wiped.
    today.day = date(2026, 8, 10)
    _trusted(s, today, clock, {"hotspot": 4.355})
    assert s.roll({"hotspot": 4.355}) == {"hotspot": 4.355}
    assert s.periods["hotspot"].period_start == "2026-08-01"


def test_a_real_change_of_month_still_begins_a_period_without_a_time_server(tmp_path):
    """The gate must not become a freeze. A real boundary sees the date move
    and STAY moved, which is exactly what "the date has held" means: the test
    moves the date and the running time together, as the router lives it."""
    today = FrozenToday(date(2026, 7, 31))
    clock = FakeClock()
    s = UsageStore(tmp_path, clock=clock, today=today)
    _trusted(s, today, clock, {"hotspot": 4.355})
    assert s.periods["hotspot"].period_start == "2026-07-01"

    today.day = date(2026, 8, 1)
    assert _spaced(s, clock, {"hotspot": 4.355}, DATE_TRUST_MIN_CHECKS + 1) == {"hotspot": 0.0}, (
        "a real month change without a time server never rolled"
    )
    assert s.periods["hotspot"].period_start == "2026-08-01"
    assert s.periods["hotspot"].previous_usage_gb == pytest.approx(4.355)


class _Router:
    """The real ledger and store over one state directory, one boot at a time."""

    def __init__(self, tmp_path, day: date) -> None:
        self.clock, self.today = FakeClock(), FrozenToday(day)
        self.store = UsageStore(tmp_path, clock=self.clock, today=self.today)
        self.ledger = UsageLedger(self.store, clock=self.clock)
        match = PathMatch(type="interface", interface="eth0")
        self.path = PathRuntime(
            name="hotspot", config=PathConfig(name="hotspot", tier=1, match=match)
        )
        self.total = 0
        self.ledger.load([self.path], {})
        self.count(0.0)

    def count(self, gb: float) -> None:
        self.total += round(gb * 1e9)
        self.ledger.accumulate([self.path], MemoryLinkCounters({"hotspot": (self.total, 0)}))

    def hold(self) -> None:
        for _ in range(DATE_TRUST_MIN_CHECKS + 1):
            self.ledger.roll([self.path], {})
            self.clock.t += DATE_TRUST_HOLD_S / DATE_TRUST_MIN_CHECKS + 0.1

    def book(self) -> tuple[str, float, float]:
        path = self.path
        return path.usage_period_start, round(path.usage_gb, 3), round(path.previous_usage_gb, 3)


@pytest.mark.parametrize("restart", [False, True], ids=["running", "restarted"])
def test_bytes_counted_while_the_date_proves_itself_open_the_new_month(tmp_path, restart):
    router = _Router(tmp_path, date(2026, 7, 31))
    router.hold()
    router.count(4.0)
    router.ledger.save([router.path], force=True)
    if restart:
        router = _Router(tmp_path, date(2026, 8, 1))
    router.today.day = date(2026, 8, 1)
    router.ledger.roll([router.path], {})
    router.count(1.5)
    router.hold()
    assert router.book() == ("2026-08-01", 1.5, 4.0)


def test_restarts_during_the_hold_keep_the_new_months_bytes_in_the_new_month(tmp_path):
    router = _Router(tmp_path, date(2026, 7, 31))
    router.hold()
    router.count(4.0)
    router.ledger.save([router.path], force=True)
    for _ in range(3):
        router = _Router(tmp_path, date(2026, 8, 1))
        router.ledger.roll([router.path], {})
        router.count(0.5)
        router.ledger.save([router.path], force=True)
    router.hold()
    assert router.book() == ("2026-08-01", 1.5, 4.0)


def test_a_clock_that_crosses_midnight_twice_splits_the_month_at_the_first(tmp_path):
    router = _Router(tmp_path, date(2026, 7, 31))
    router.hold()
    router.count(4.0)
    for day in (date(2026, 8, 1), date(2026, 7, 31), date(2026, 8, 1)):
        router.today.day = day
        router.ledger.roll([router.path], {})
        router.count(0.5)
    router.hold()
    assert router.book() == ("2026-08-01", 1.5, 4.0)


SEPTEMBER, AUGUST = date(2026, 9, 5), date(2026, 8, 10)


@pytest.mark.parametrize("restart", [False, True], ids=["running", "restarted"])
@pytest.mark.parametrize(
    "seen", [[SEPTEMBER, AUGUST], [AUGUST, SEPTEMBER, AUGUST], [SEPTEMBER, AUGUST] * 3]
)
def test_a_wrong_date_ahead_does_not_move_the_split(tmp_path, seen, restart):
    """Every date seen lies past July, so what July closes with does not change."""
    router = _Router(tmp_path, date(2026, 7, 20))
    router.hold()
    router.count(4.0)
    router.ledger.save([router.path], force=True)
    router = _Router(tmp_path, seen[0])
    for day in seen:
        router.today.day = day
        router.ledger.roll([router.path], {})
        router.count(0.5)
        if restart:
            router.ledger.save([router.path], force=True)
            router = _Router(tmp_path, day)
    router.hold()
    assert router.book() == ("2026-08-01", 0.5 * len(seen), 4.0)


def test_a_month_that_never_had_a_trusted_date_counts_into_the_next(tmp_path):
    """Its bytes have no record of their own. Too much against the cap, not too little."""
    router = _Router(tmp_path, date(2026, 7, 31))
    router.hold()
    router.count(4.0)
    router.ledger.save([router.path], force=True)
    router = _Router(tmp_path, date(2026, 8, 1))
    router.count(1.0)
    router.ledger.save([router.path], force=True)
    router = _Router(tmp_path, SEPTEMBER)
    router.hold()
    assert router.book() == ("2026-09-01", 1.0, 4.0)


@pytest.mark.parametrize("bad", ["NaN", "1e999", "-1.0", '"four"', "null"])
def test_a_damaged_split_counts_everything_into_the_new_month(tmp_path, bad):
    leg = f'{{"usage_gb": 5.0, "period_start": "2026-07-01", "pending_usage_gb": {bad}}}'
    (tmp_path / "usage.json").write_text(f'{{"version": 2, "legs": {{"hotspot": {leg}}}}}')
    router = _Router(tmp_path, AUGUST)
    router.hold()
    assert router.book() == ("2026-08-01", 5.0, 0.0)


def test_a_date_that_was_wrong_leaves_no_split_for_the_real_month_change(tmp_path):
    router = _Router(tmp_path, date(2026, 7, 10))
    router.hold()
    router.count(1.0)
    router.today.day = date(2026, 8, 1)
    router.ledger.roll([router.path], {})
    router.today.day = date(2026, 7, 10)
    router.hold()
    router.count(3.0)
    router.today.day = date(2026, 8, 1)
    router.hold()
    assert router.book() == ("2026-08-01", 0.0, 4.0)


@pytest.mark.parametrize("bad", ["NaN", "Infinity", "1e999", "-1.0"])
def test_a_count_that_is_no_number_starts_from_zero(tmp_path, bad):
    leg = f'{{"usage_gb": {bad}, "period_start": "2026-08-01"}}'
    (tmp_path / "usage.json").write_text(f'{{"version": 2, "legs": {{"hotspot": {leg}}}}}')
    router = _Router(tmp_path, date(2026, 8, 10))
    router.count(2.0)
    router.hold()
    assert router.book() == ("2026-08-01", 2.0, 0.0)


def test_a_clock_a_month_behind_does_not_cost_the_running_month(tmp_path):
    """A router starts with an old date and has no internet for some minutes. That
    file looks the same as one a clock ahead left behind, so neither is touched."""
    router = _Router(tmp_path, date(2026, 7, 31))
    router.hold()
    router.count(3.0)
    router.today.day = date(2026, 8, 5)
    router.hold()
    router.count(2.0)
    router.ledger.save([router.path], force=True)

    router = _Router(tmp_path, date(2026, 7, 20))
    router.hold()
    assert router.book() == ("2026-08-01", 2.0, 3.0)
    router.today.day = date(2026, 8, 10)
    router.hold()
    assert router.book() == ("2026-08-01", 2.0, 3.0)


def test_a_link_first_seen_after_the_date_was_trusted_rolls_too(tmp_path):
    clock, today = FakeClock(), FrozenToday(date(2026, 7, 31))
    s = UsageStore(tmp_path, clock=clock, today=today)
    _trusted(s, today, clock, {"hotspot": 4.0})
    today.day = date(2026, 8, 5)
    _trusted(s, today, clock, {})
    assert s.roll({"hotspot": 4.0, "new": 1.0}) == {"hotspot": 0.0, "new": 1.0}
    assert s.periods["hotspot"].previous_usage_gb == pytest.approx(4.0)


def test_a_legs_field_that_is_no_table_starts_from_zero(tmp_path):
    (tmp_path / "usage.json").write_text(json.dumps({"version": 2, "legs": ["damaged"]}))
    assert UsageStore(tmp_path).load() == {}


def test_the_log_says_once_that_a_date_was_not_trusted(tmp_path, caplog):
    """A deferral nobody can see is a deferral that looks like a hang. One
    line per episode - this runs twice a second, not once."""
    today = FrozenToday(date(2026, 8, 10))
    clock = FakeClock()
    s = UsageStore(tmp_path, clock=clock, today=today)
    _trusted(s, today, clock, {"hotspot": 4.355})

    today.day = date(2026, 9, 5)
    with caplog.at_level(logging.WARNING, logger="zippie.store"):
        for _ in range(50):
            s.roll({"hotspot": 4.355})
    lines = [r for r in caplog.records if "not trusted" in r.getMessage()]
    assert lines, "a held-back boundary rolled without a word in the log"
    assert len(lines) == 1, "the untrusted date was logged more than once"
