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
some minutes. A stored period in the future of a trusted date is taken back,
and the count of the previous period is added to the present one.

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


def test_a_stored_period_in_the_future_is_mended_with_no_loss_of_count(tmp_path):
    """The file the old behaviour leaves behind: August's count sits in
    "previous" and the anchor claims September. Once the date is trusted
    again, the take-back restores the count into the present period."""
    (tmp_path / "usage.json").write_text(
        json.dumps(
            {
                "version": 2,
                "legs": {
                    "hotspot": {
                        "usage_gb": 0.0,
                        "period_start": "2026-09-01",
                        "previous_usage_gb": 4.355,
                        "previous_period_start": "2026-08-01",
                    }
                },
            }
        )
    )
    today = FrozenToday(date(2026, 8, 10))
    clock = FakeClock()
    s = UsageStore(tmp_path, clock=clock, today=today)
    # The mend is a boundary decision, so it waits for a trusted date like
    # every other one; loading the file alone keeps the count as it lies.
    assert s.load() == {"hotspot": 0.0}
    assert _trusted(s, today, clock, {"hotspot": 0.0}) == {"hotspot": 4.355}
    rec = s.periods["hotspot"]
    assert rec.usage_gb == pytest.approx(4.355), "the month's count was not restored"
    assert rec.period_start == "2026-08-01"
    assert rec.previous_usage_gb == 0.0, "the mend kept a previous total it had folded in"


def _false_period_on_disk(tmp_path, previous_start: str) -> tuple[UsageLedger, PathRuntime]:
    """What an older build left behind: a September anchor while it is August."""
    leg = {
        "usage_gb": 0.0,
        "period_start": "2026-09-01",
        "previous_usage_gb": 4.0,
        "previous_period_start": previous_start,
    }
    (tmp_path / "usage.json").write_text(json.dumps({"version": 2, "legs": {"hotspot": leg}}))
    clock = FakeClock()
    store = UsageStore(tmp_path, clock=clock, today=FrozenToday(date(2026, 8, 10)))
    ledger = UsageLedger(store, clock=clock)
    path = PathRuntime(
        name="hotspot",
        config=PathConfig(
            name="hotspot", tier=1, match=PathMatch(type="interface", interface="eth0")
        ),
    )
    ledger.load([path], {})
    # Traffic after the false roll, counted by the real ledger: 1.5 GB.
    ledger.accumulate([path], MemoryLinkCounters({"hotspot": (0, 0)}))
    ledger.accumulate([path], MemoryLinkCounters({"hotspot": (500_000_000, 1_000_000_000)}))
    assert path.usage_gb == pytest.approx(1.5)
    for _ in range(DATE_TRUST_MIN_CHECKS + 1):
        clock.t += DATE_TRUST_HOLD_S / DATE_TRUST_MIN_CHECKS + 0.1
        ledger.roll([path], {})
    return ledger, path


def test_the_take_back_keeps_what_was_counted_since_the_false_roll(tmp_path):
    """The false roll set the counter to zero, so both numbers are real traffic.
    Dropping either one lets a paid plan be overspent without a trace."""
    ledger, path = _false_period_on_disk(tmp_path, "2026-08-01")
    assert path.usage_gb == pytest.approx(5.5)
    assert path.usage_period_start == "2026-08-01"
    assert ledger.store.periods["hotspot"].previous_usage_gb == 0.0


def test_the_take_back_does_not_charge_an_older_month_to_this_one(tmp_path):
    """The router was off over the end of July and woke with a September date."""
    ledger, path = _false_period_on_disk(tmp_path, "2026-07-01")
    assert path.usage_gb == pytest.approx(1.5)
    assert path.usage_period_start == "2026-08-01"
    rec = ledger.store.periods["hotspot"]
    assert (rec.previous_usage_gb, rec.previous_period_start) == (4.0, "2026-07-01")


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
