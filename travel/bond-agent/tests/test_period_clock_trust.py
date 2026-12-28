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
import subprocess
import time
from datetime import date
from pathlib import Path

import pytest

from tests.test_usage_period import FakeClock, FrozenToday
from zippie.config import PathConfig, PathMatch
from zippie.models import PathRuntime
from zippie.store import (
    DATE_TRUST_HOLD_S,
    DATE_TRUST_MIN_CHECKS,
    DATE_TRUST_STAMP_BOUND_S,
    NTP_STAMP_PATH,
    UsageStore,
    ntp_stamp_trusts,
    read_ntp_stamp,
)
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


# The stamp's two clocks. The calendar date is injected separately, the way
# the other tests freeze it. A pair that matches means the wall clock has not
# been stepped since the time client wrote the stamp.
_WALL = 1_800_000_000.0
_BOOT = 10_000.0
_STAMP_SH = Path(__file__).resolve().parents[2] / "gl-mt3000" / "ntp-stamp.sh"
_DEPLOY = Path(__file__).resolve().parents[3] / "scripts" / "deploy-openwrt.sh"


class _Clocks:
    """Wall seconds, boot seconds, and the stamp the time client left."""

    def __init__(
        self,
        wall: float = _WALL,
        boot: float = _BOOT,
        stamp: tuple[float, float] | None = None,
    ) -> None:
        self.wall = wall
        self.boot = boot
        self.stamp = (wall, boot) if stamp is None else stamp

    def wall_clock(self) -> float:
        return self.wall

    def boot_clock(self) -> float:
        return self.boot

    def ntp_stamp(self) -> tuple[float, float] | None:
        return self.stamp


def _synced(tmp_path, day: date, clocks: _Clocks):
    """Ledger and store over a file, with the stamp injected."""
    clock, today = FakeClock(), FrozenToday(day)
    store = UsageStore(
        tmp_path,
        clock=clock,
        today=today,
        ntp_stamp=clocks.ntp_stamp,
        wall_clock=clocks.wall_clock,
        boot_clock=clocks.boot_clock,
    )
    ledger = UsageLedger(store, clock=clock)
    match = PathMatch(type="interface", interface="eth0")
    path = PathRuntime(name="hotspot", config=PathConfig(name="hotspot", tier=1, match=match))
    ledger.load([path], {})
    return ledger, path, store


def _august_file_after_july(tmp_path) -> None:
    """July counted 3.0 GB, then August counted 2.0 GB. No stamp is involved.

    The numbers are the month-behind fixture: the previous period holds 3.0
    and the future period holds 2.0, so a mend is 3.0 + 2.0 = 5.0.
    """
    router = _Router(tmp_path, date(2026, 7, 31))
    router.hold()
    router.count(3.0)
    router.today.day = date(2026, 8, 5)
    router.hold()
    router.count(2.0)
    router.ledger.save([router.path], force=True)


def test_the_stamp_bound_rejects_a_two_second_step():
    """Two seconds is the whole allowance. The reads are not atomic, and a
    leap second steps the wall clock by one. A difference of the bound itself
    is not inside it, and neither is a stamp from the future of either clock.
    """
    assert DATE_TRUST_STAMP_BOUND_S == 2.0
    wall, boot = _WALL, _BOOT
    assert ntp_stamp_trusts(wall, boot, (wall, boot))
    assert ntp_stamp_trusts(wall + 1.9, boot, (wall, boot))
    assert not ntp_stamp_trusts(wall + 2.0, boot, (wall, boot))
    assert not ntp_stamp_trusts(wall, boot, None)
    assert not ntp_stamp_trusts(wall, boot, (wall + 2.1, boot))
    assert not ntp_stamp_trusts(wall, boot, (wall, boot + 3.0))
    assert not ntp_stamp_trusts(-1.0, boot, (wall, boot))
    # The wall stamp is whole seconds and keeps the bound. Boot time cannot
    # be ahead by any amount inside one boot.
    assert ntp_stamp_trusts(wall, boot, (wall + 1.0, boot))
    assert not ntp_stamp_trusts(wall, boot, (wall, boot + 0.001))


def test_read_ntp_stamp_wants_two_finite_numbers(tmp_path):
    path = tmp_path / "stamp"
    assert read_ntp_stamp(path) is None
    path.write_text("not a stamp\n")
    assert read_ntp_stamp(path) is None
    path.write_text("1800000000\n")
    assert read_ntp_stamp(path) is None
    path.write_text("1800000000 10000 extra\n")
    assert read_ntp_stamp(path) is None
    path.write_text("nan 10000\n")
    assert read_ntp_stamp(path) is None
    path.write_text("-1 10000\n")
    assert read_ntp_stamp(path) is None
    path.write_text("1800000000.0 10000.5\n")
    assert read_ntp_stamp(path) == (1_800_000_000.0, 10_000.5)


def test_a_stored_future_period_is_mended_once_and_across_a_restart(tmp_path):
    """The ticket's file: August holds 2.0 GB and the previous July holds 3.0.
    A trusted July adds those once, 5.0 GB in July. A restart before the write
    computes 5.0 again from the old file, not 8.0. A restart after the write
    loads 5.0 and does not add a second time.
    """
    _august_file_after_july(tmp_path)
    clocks = _Clocks()
    ledger, path, store = _synced(tmp_path, date(2026, 7, 20), clocks)
    assert (path.usage_period_start, round(path.usage_gb, 3), round(path.previous_usage_gb, 3)) == (
        "2026-07-01",
        5.0,
        0.0,
    ), (
        f"future period left at {path.usage_period_start} with {path.usage_gb} GB; "
        "the previous 3.0 GB was not added to the 2.0 GB already in it"
    )
    assert ledger.roll([path], {}) == ()
    assert round(path.usage_gb, 3) == 5.0

    # The file on disk is still the August record. A new process adds once.
    again, again_path, _store = _synced(tmp_path, date(2026, 7, 20), clocks)
    assert round(again_path.usage_gb, 3) == 5.0
    assert again_path.usage_period_start == "2026-07-01"
    assert again.roll([again_path], {}) == ()

    assert store.maybe_flush({"hotspot": path.usage_gb}, force=True)
    restored, restored_path, _store = _synced(tmp_path, date(2026, 7, 20), clocks)
    assert (
        restored_path.usage_period_start,
        round(restored_path.usage_gb, 3),
        round(restored_path.previous_usage_gb, 3),
    ) == ("2026-07-01", 5.0, 0.0)
    assert restored.roll([restored_path], {}) == ()


def test_a_future_period_without_a_previous_period_is_not_merged(tmp_path):
    """No previous period means there is no count to add. Nothing is merged:
    the 2.0 GB stays 2.0 GB, and no previous count appears.

    The period moves back to the present month. This test used to expect
    2026-08-01, which left a first month in the future. The date it expects
    is now 2026-07-01.
    """
    leg = '{"usage_gb": 2.0, "period_start": "2026-08-01"}'
    (tmp_path / "usage.json").write_text(f'{{"version": 2, "legs": {{"hotspot": {leg}}}}}')
    _ledger, path, _store = _synced(tmp_path, date(2026, 7, 20), _Clocks())
    assert path.usage_period_start == "2026-07-01"
    assert round(path.usage_gb, 3) == 2.0
    assert path.previous_usage_gb == 0.0


def test_a_new_leg_taken_back_from_a_future_month_rolls_when_that_month_arrives(tmp_path):
    """A new leg adopted while the clock read August has no previous period.
    The stamp moves it to July and keeps the count. August 1 then rolls, so
    July's gigabytes do not stay on August's cap.
    """
    mono = FakeClock()
    mono.t = 100.0
    today = FrozenToday(date(2026, 8, 5))
    stamp: list[tuple[float, float] | None] = [None]
    wall = [1_786_000_000.0]
    store = UsageStore(
        tmp_path,
        clock=mono,
        today=today,
        ntp_stamp=lambda: stamp[0],
        wall_clock=lambda: wall[0],
        boot_clock=lambda: mono.t,
    )
    usage = {"sim2": 0.5}
    usage = store.roll(usage)
    mono.t += 60.0
    usage = store.roll(usage)
    mono.t += DATE_TRUST_HOLD_S
    usage = store.roll(usage)
    assert store.periods["sim2"].period_start == "2026-08-01"
    assert store.periods["sim2"].previous_period_start == ""

    today.day = date(2026, 7, 20)
    wall[0] = 1_784_500_000.0
    mono.t += 10.0
    stamp[0] = (wall[0], mono.t)
    usage = store.roll(usage)
    assert store.periods["sim2"].period_start == "2026-07-01"
    assert round(store.periods["sim2"].usage_gb, 3) == 0.5

    usage["sim2"] = 20.0
    mono.t += 10.0
    wall[0] += 10.0
    usage = store.roll(usage)

    today.day = date(2026, 8, 1)
    wall[0] += 86400.0 * 12
    mono.t += 86400.0 * 12
    stamp[0] = (wall[0], mono.t)
    usage = store.roll(usage)
    assert usage["sim2"] == 0.0
    assert store.periods["sim2"].previous_period_start == "2026-07-01"
    assert store.periods["sim2"].previous_usage_gb == 20.0


def test_a_recorded_previous_of_zero_still_mends_the_period(tmp_path):
    """Zero is a count. An empty previous period is the absence, not a zero."""
    leg = (
        '{"usage_gb": 2.0, "period_start": "2026-08-01", '
        '"previous_usage_gb": 0.0, "previous_period_start": "2026-07-01"}'
    )
    (tmp_path / "usage.json").write_text(f'{{"version": 2, "legs": {{"hotspot": {leg}}}}}')
    _ledger, path, _store = _synced(tmp_path, date(2026, 7, 20), _Clocks())
    assert path.usage_period_start == "2026-07-01"
    assert round(path.usage_gb, 3) == 2.0
    assert path.previous_usage_gb == 0.0


def test_a_stamp_off_by_the_bound_does_not_take_a_period_back(tmp_path):
    """A moved clock, including one copied onto a router whose boot time is
    not the stamp's, leaves the future period where it is.
    """
    _august_file_after_july(tmp_path)
    # Running wall is a day behind the stamp and boot has moved on: the
    # difference is far outside 2 seconds. Exactly the bound is also out.
    moved = _Clocks(wall=_WALL - 86_400.0, boot=_BOOT + 10.0, stamp=(_WALL, _BOOT))
    _ledger, path, _store = _synced(tmp_path, date(2026, 7, 20), moved)
    assert path.usage_period_start == "2026-08-01"
    assert round(path.usage_gb, 3) == 2.0
    assert round(path.previous_usage_gb, 3) == 3.0

    edged = _Clocks(wall=_WALL + DATE_TRUST_STAMP_BOUND_S, boot=_BOOT, stamp=(_WALL, _BOOT))
    _ledger, path, _store = _synced(tmp_path, date(2026, 7, 20), edged)
    assert path.usage_period_start == "2026-08-01"
    assert round(path.usage_gb, 3) == 2.0


def test_a_stamp_ahead_of_the_running_clock_does_not_take_a_period_back(tmp_path):
    _august_file_after_july(tmp_path)
    ahead = _Clocks(stamp=(_WALL + DATE_TRUST_STAMP_BOUND_S + 1.0, _BOOT))
    _ledger, path, _store = _synced(tmp_path, date(2026, 7, 20), ahead)
    assert path.usage_period_start == "2026-08-01"
    assert round(path.usage_gb, 3) == 2.0
    assert round(path.previous_usage_gb, 3) == 3.0


def test_two_legs_keep_their_own_previous_counts(tmp_path):
    """Each leg adds its own previous count. 3.0 + 2.0 and 1.5 + 0.5 are not
    crossed, and they are not summed into one another.
    """
    legs = {
        "hotspot": {
            "usage_gb": 2.0,
            "period_start": "2026-08-01",
            "previous_usage_gb": 3.0,
            "previous_period_start": "2026-07-01",
        },
        "ethernet": {
            "usage_gb": 0.5,
            "period_start": "2026-08-01",
            "previous_usage_gb": 1.5,
            "previous_period_start": "2026-07-01",
        },
    }
    (tmp_path / "usage.json").write_text(json.dumps({"version": 2, "legs": legs}))
    clock, today = FakeClock(), FrozenToday(date(2026, 7, 20))
    clocks = _Clocks()
    store = UsageStore(
        tmp_path,
        clock=clock,
        today=today,
        ntp_stamp=clocks.ntp_stamp,
        wall_clock=clocks.wall_clock,
        boot_clock=clocks.boot_clock,
    )
    ledger = UsageLedger(store, clock=clock)
    match = PathMatch(type="interface", interface="eth0")
    paths = [
        PathRuntime(name="hotspot", config=PathConfig(name="hotspot", tier=1, match=match)),
        PathRuntime(name="ethernet", config=PathConfig(name="ethernet", tier=1, match=match)),
    ]
    ledger.load(paths, {})
    by_name = {p.name: p for p in paths}
    assert round(by_name["hotspot"].usage_gb, 3) == 5.0
    assert round(by_name["ethernet"].usage_gb, 3) == 2.0
    assert by_name["hotspot"].usage_period_start == "2026-07-01"
    assert by_name["ethernet"].usage_period_start == "2026-07-01"


def test_a_synced_stamp_rolls_a_real_month_change_without_waiting(tmp_path):
    """The stamp is the time-server half of the trust rule. A month that has
    actually arrived rolls on the first check, with no hold.
    """
    clocks = _Clocks()
    clock, today = FakeClock(), FrozenToday(date(2026, 7, 31))
    store = UsageStore(
        tmp_path,
        clock=clock,
        today=today,
        ntp_stamp=clocks.ntp_stamp,
        wall_clock=clocks.wall_clock,
        boot_clock=clocks.boot_clock,
    )
    assert store.roll({"hotspot": 4.0}) == {"hotspot": 4.0}
    assert store.periods["hotspot"].period_start == "2026-07-01"
    today.day = date(2026, 8, 1)
    # Both clocks moved together: the stamp was refreshed, nobody stepped
    # the wall clock on its own.
    clocks.wall += 86_400.0
    clocks.boot += 86_400.0
    clocks.stamp = (clocks.wall, clocks.boot)
    assert store.roll({"hotspot": 4.0}) == {"hotspot": 0.0}
    assert store.periods["hotspot"].period_start == "2026-08-01"
    assert store.periods["hotspot"].previous_usage_gb == pytest.approx(4.0)


def test_a_wall_jump_the_stamp_did_not_record_does_not_begin_a_period(tmp_path):
    """One check ahead, and the stamp still names the old clocks. That is the
    glitch, not a step the client recorded.
    """
    clocks = _Clocks()
    clock, today = FakeClock(), FrozenToday(date(2026, 8, 10))
    store = UsageStore(
        tmp_path,
        clock=clock,
        today=today,
        ntp_stamp=clocks.ntp_stamp,
        wall_clock=clocks.wall_clock,
        boot_clock=clocks.boot_clock,
    )
    assert store.roll({"hotspot": 4.355}) == {"hotspot": 4.355}
    assert store.periods["hotspot"].period_start == "2026-08-01"
    today.day = date(2026, 9, 5)
    clocks.wall += 86_400.0 * 26
    clocks.boot += 1.0
    assert store.roll({"hotspot": 4.355}) == {"hotspot": 4.355}
    assert store.periods["hotspot"].period_start == "2026-08-01"
    assert store.periods["hotspot"].previous_usage_gb == 0.0


def test_a_stamp_that_does_not_match_is_logged_once_and_a_missing_one_is_not(tmp_path, caplog):
    clocks = _Clocks(stamp=(_WALL - 86_400.0, _BOOT))
    clock, today = FakeClock(), FrozenToday(date(2026, 8, 10))
    store = UsageStore(
        tmp_path,
        clock=clock,
        today=today,
        ntp_stamp=clocks.ntp_stamp,
        wall_clock=clocks.wall_clock,
        boot_clock=clocks.boot_clock,
    )
    with caplog.at_level(logging.WARNING, logger="zippie.store"):
        store.roll({"hotspot": 1.0})
        store.roll({"hotspot": 1.0})
    stamped = [r for r in caplog.records if "time-server stamp" in r.getMessage()]
    assert len(stamped) == 1

    caplog.clear()
    quiet = UsageStore(
        tmp_path,
        clock=clock,
        today=today,
        ntp_stamp=lambda: None,
        wall_clock=clocks.wall_clock,
        boot_clock=clocks.boot_clock,
    )
    with caplog.at_level(logging.WARNING, logger="zippie.store"):
        quiet.roll({"hotspot": 1.0})
    assert not [r for r in caplog.records if "time-server stamp" in r.getMessage()]


# What the client's networking/ntpd.c (1.36.1) reports. "step" is the sync even
# though stratum is 16: clamp_pollexp_and_set_MAXSTRAT runs before run_script
# ("step"). A "stratum" event is the peer's stratum plus one, and a packet
# above 15 is rejected, so 1..15 is synced and 16 is not. "unsync" and
# "periodic" are not synced reports. "periodic" can still carry the old
# stratum after a step this script did not make.
@pytest.mark.parametrize(
    ("action", "stratum", "writes"),
    [
        ("step", "16", True),
        ("step", None, True),
        ("stratum", "1", True),
        ("stratum", "15", True),
        ("stratum", "16", False),
        ("stratum", "0", False),
        ("stratum", "", False),
        ("stratum", "nope", False),
        ("unsync", "16", False),
        ("periodic", "2", False),
        ("periodic", "16", False),
        ("", None, False),
        ("alarm", "2", False),
    ],
)
def test_the_stamp_script_writes_only_on_a_synced_event(tmp_path, action, stratum, writes):
    dest = tmp_path / "stamp"
    env = {"PATH": "/usr/bin:/bin", "ACTION": action, "ZIPPIE_NTP_STAMP_PATH": str(dest)}
    if stratum is not None:
        env["stratum"] = stratum
    done = subprocess.run(
        ["sh", str(_STAMP_SH)],
        env=env,
        check=False,
        capture_output=True,
        text=True,
        timeout=5,
    )
    assert done.returncode == 0, done.stderr
    if not writes:
        assert not dest.exists()
        assert not NTP_STAMP_PATH.exists()
        return
    text = dest.read_text().split()
    assert len(text) == 2
    assert abs(float(text[0]) - time.time()) < 5
    up = float(Path("/proc/uptime").read_text().split()[0])
    assert abs(float(text[1]) - up) < 5
    assert not NTP_STAMP_PATH.exists()
    assert not list(tmp_path.glob("zippie-ntp-stamp.*.new"))


def test_the_deploy_installs_the_stamp_where_hotplug_runs_it():
    """A copy under /etc/zippie is never invoked. The client's hotplug runs
    the executables in /etc/hotplug.d/ntp, and only the travel-router deploy
    does that copy.
    """
    code = "\n".join(
        line for line in _DEPLOY.read_text().splitlines() if not line.lstrip().startswith("#")
    )
    assert "travel/gl-mt3000/ntp-stamp.sh" in code
    assert "/etc/hotplug.d/ntp/20-zippie-ntp-stamp" in code
    assert str(NTP_STAMP_PATH) in _STAMP_SH.read_text()


def _leg_file(tmp_path, **legs: dict) -> None:
    (tmp_path / "usage.json").write_text(json.dumps({"version": 2, "legs": legs}))


def _synced_store(tmp_path, day: date, clocks: _Clocks | None = None) -> UsageStore:
    """A store whose stamp matches, over whatever file is already in tmp_path."""
    clocks = clocks or _Clocks()
    return UsageStore(
        tmp_path,
        clock=FakeClock(),
        today=FrozenToday(day),
        ntp_stamp=clocks.ntp_stamp,
        wall_clock=clocks.wall_clock,
        boot_clock=clocks.boot_clock,
    )


def test_a_changed_billing_day_is_not_a_period_in_the_future(tmp_path):
    """20 July, the running period began on 1 July. The operator sets the billing day to 25.

    That makes the computed start 25 June. 25 June is before 1 July, and the
    old test treated every such pair as a future period, so June's 30 GB was
    added to July's 2 GB. 1 July does not begin after 20 July, so it is not
    a future period.
    """
    _leg_file(
        tmp_path,
        hotspot={
            "usage_gb": 2.0,
            "period_start": "2026-07-01",
            "previous_usage_gb": 30.0,
            "previous_period_start": "2026-06-01",
        },
    )
    store = _synced_store(tmp_path, date(2026, 7, 20))
    got = store.load({"hotspot": 25})
    rec = store.periods["hotspot"]
    assert got["hotspot"] == 2.0, (got, rec)
    assert rec.period_start == "2026-07-01"
    assert rec.previous_usage_gb == 30.0
    assert rec.previous_period_start == "2026-06-01"


def test_a_renamed_leg_is_not_a_period_in_the_future(tmp_path):
    """The name is the usage key. Renaming hotspot to phone, and giving phone
    billing day 25, moves the computed start back to 25 June the same way a
    billing-day edit does. The stored 1 July still does not begin after today.
    """
    _leg_file(
        tmp_path,
        phone={
            "usage_gb": 2.0,
            "period_start": "2026-07-01",
            "previous_usage_gb": 30.0,
            "previous_period_start": "2026-06-01",
        },
    )
    store = _synced_store(tmp_path, date(2026, 7, 20))
    got = store.load({"phone": 25})
    rec = store.periods["phone"]
    assert got["phone"] == 2.0, (got, rec)
    assert rec.period_start == "2026-07-01"
    assert rec.previous_usage_gb == 30.0
    assert rec.previous_period_start == "2026-06-01"


def test_a_time_zone_moved_west_across_the_first_says_what_the_bytes_do(tmp_path):
    """Local date comes from localtime. On 1 August the period holds 2.0 GB and
    July holds 30.0. Moving the zone west across midnight makes today 31 July,
    so August begins after today and July is the present period: the 2.0 is
    added to the 30.0. Moving back opens August at 0.0 and keeps 32.0 as July.
    The 2.0 is inside that 32.0, not dropped and not counted a second time.
    """
    _leg_file(
        tmp_path,
        hotspot={
            "usage_gb": 2.0,
            "period_start": "2026-08-01",
            "previous_usage_gb": 30.0,
            "previous_period_start": "2026-07-01",
        },
    )
    clocks = _Clocks()
    today = FrozenToday(date(2026, 8, 1))
    store = UsageStore(
        tmp_path,
        clock=FakeClock(),
        today=today,
        ntp_stamp=clocks.ntp_stamp,
        wall_clock=clocks.wall_clock,
        boot_clock=clocks.boot_clock,
    )
    got = store.load({})
    assert (got["hotspot"], store.periods["hotspot"].period_start) == (2.0, "2026-08-01")
    assert store.periods["hotspot"].previous_usage_gb == 30.0

    today.day = date(2026, 7, 31)
    got = store.roll(got)
    assert got["hotspot"] == 32.0
    assert store.periods["hotspot"].period_start == "2026-07-01"
    assert store.periods["hotspot"].previous_usage_gb == 0.0
    assert store.periods["hotspot"].previous_period_start == ""

    today.day = date(2026, 8, 1)
    got = store.roll(got)
    assert got["hotspot"] == 0.0
    rec = store.periods["hotspot"]
    assert rec.period_start == "2026-08-01"
    assert rec.previous_usage_gb == pytest.approx(32.0)
    assert rec.previous_period_start == "2026-07-01"


def test_a_previous_period_that_is_not_the_present_one_is_not_added(tmp_path):
    """June 30 GB, the router was off, and the first boot in July ran ahead to
    August. July never opened. August is in the future of 20 July, so the
    present period gets July's start and keeps the 2.0 already counted. June
    stays June.
    """
    _leg_file(
        tmp_path,
        hotspot={
            "usage_gb": 2.0,
            "period_start": "2026-08-01",
            "previous_usage_gb": 30.0,
            "previous_period_start": "2026-06-01",
        },
    )
    store = _synced_store(tmp_path, date(2026, 7, 20))
    got = store.load({})
    rec = store.periods["hotspot"]
    assert (got["hotspot"], rec.period_start) == (2.0, "2026-07-01"), (got, rec)
    assert rec.previous_usage_gb == 30.0
    assert rec.previous_period_start == "2026-06-01"

    assert store.maybe_flush({"hotspot": got["hotspot"]}, force=True)
    again = _synced_store(tmp_path, date(2026, 7, 20))
    got = again.load({})
    rec = again.periods["hotspot"]
    assert (got["hotspot"], rec.period_start) == (2.0, "2026-07-01")
    assert rec.previous_usage_gb == 30.0
    assert rec.previous_period_start == "2026-06-01"


def test_a_previous_period_that_cannot_be_placed_is_logged_once(tmp_path, caplog):
    """A previous period that is not a date, or that begins after the present
    one, is not a count we can add and not an older month we can leave in
    place. The file stays, and the log says so once.
    """
    _leg_file(
        tmp_path,
        hotspot={
            "usage_gb": 2.0,
            "period_start": "2026-08-01",
            "previous_usage_gb": 30.0,
            "previous_period_start": "not-a-month",
        },
    )
    store = _synced_store(tmp_path, date(2026, 7, 20))
    with caplog.at_level(logging.WARNING, logger="zippie.store"):
        got = store.load({})
        store.roll(got)
    rec = store.periods["hotspot"]
    assert rec.period_start == "2026-08-01"
    assert rec.usage_gb == 2.0
    assert rec.previous_usage_gb == 30.0
    assert rec.previous_period_start == "not-a-month"
    lines = [r for r in caplog.records if "cannot place previous period" in r.getMessage()]
    assert len(lines) == 1

    caplog.clear()
    _leg_file(
        tmp_path,
        hotspot={
            "usage_gb": 2.0,
            "period_start": "2026-08-01",
            "previous_usage_gb": 4.0,
            "previous_period_start": "2026-09-01",
        },
    )
    later = _synced_store(tmp_path, date(2026, 7, 20))
    with caplog.at_level(logging.WARNING, logger="zippie.store"):
        later.load({})
    rec = later.periods["hotspot"]
    assert rec.period_start == "2026-08-01"
    assert rec.previous_usage_gb == 4.0
    assert rec.previous_period_start == "2026-09-01"
    assert len([r for r in caplog.records if "cannot place previous period" in r.getMessage()]) == 1


def test_attack_openwrt_hotplug_call_sources_stamp_script_with_subsystem_in_dollar_1(tmp_path):
    """OpenWrt hotplug-call sources the script with $1 set to ntp. The stamp
    path must not come from $1, or the file written is ./ntp and the real
    stamp is never created.
    """
    want_stamp = tmp_path / "var-run" / "zippie-ntp-stamp"
    want_stamp.parent.mkdir()
    script_copy = tmp_path / "20-zippie-ntp-stamp"
    script_copy.write_text(_STAMP_SH.read_text().replace(str(NTP_STAMP_PATH), str(want_stamp)))
    script_copy.chmod(0o755)
    run_cwd = tmp_path / "root-cwd"
    run_cwd.mkdir()
    done = subprocess.run(
        [
            "sh",
            "-c",
            'script="$1"; set -- ntp; ( [ -f "$script" ] && . "$script" )',
            "hotplug-call",
            str(script_copy),
        ],
        cwd=run_cwd,
        env={"PATH": "/usr/bin:/bin", "ACTION": "step", "stratum": "16"},
        capture_output=True,
        text=True,
        check=False,
        timeout=5,
    )
    assert done.returncode == 0, done.stderr
    assert want_stamp.exists(), (
        f"stamp was NOT written to {want_stamp}; cwd files={list(run_cwd.iterdir())!r}"
    )
    assert not (run_cwd / "ntp").exists(), "script wrote stray ./ntp using $1 from hotplug-call"
    text = want_stamp.read_text().split()
    assert len(text) == 2


def test_attack_unrelated_older_previous_period_is_not_added_to_current_month(tmp_path):
    """May is already billed. Taking August back into July must not add May."""
    _leg_file(
        tmp_path,
        hotspot={
            "usage_gb": 2.0,
            "period_start": "2026-08-01",
            "previous_usage_gb": 12.0,
            "previous_period_start": "2026-05-01",
        },
    )
    _ledger, path, store = _synced(tmp_path, date(2026, 7, 20), _Clocks())
    assert round(path.usage_gb, 3) != 14.0, (
        "May's 12.0 GB was added to July, producing usage_gb=" + str(path.usage_gb)
    )
    assert path.usage_period_start == "2026-07-01"
    assert path.usage_gb == pytest.approx(2.0)
    assert store.periods["hotspot"].previous_usage_gb == 12.0
    assert store.periods["hotspot"].previous_period_start == "2026-05-01"


def test_attack_stamp_from_future_of_running_clock_is_not_trusted(tmp_path):
    """Boot time does not go backwards in one boot, so a stamp ahead of it is
    not trusted. One and a half seconds is inside the wall bound and still
    ahead of boot.
    """
    future_stamp = (_WALL + 1.5, _BOOT + 1.5)
    assert not ntp_stamp_trusts(_WALL, _BOOT, future_stamp), (
        "ntp_stamp_trusts accepted a stamp 1.5s in the future of both clocks"
    )
    _august_file_after_july(tmp_path)
    _ledger, path, _store = _synced(
        tmp_path, date(2026, 7, 20), _Clocks(wall=_WALL, boot=_BOOT, stamp=future_stamp)
    )
    assert path.usage_period_start == "2026-08-01"


@pytest.mark.parametrize(
    "leg",
    [
        {"usage_gb": 2.0, "period_start": "2026-08-01", "previous_period_start": "2026-07-01"},
        {
            "usage_gb": 2.0,
            "period_start": "2026-08-01",
            "previous_period_start": "2026-07-01",
            "previous_usage_gb": "corrupt",
        },
    ],
    ids=["missing-previous-count", "corrupt-previous-count"],
)
def test_attack_missing_or_corrupt_previous_usage_gb_must_not_take_period_back(tmp_path, leg):
    """A missing or damaged previous count is not a zero. The file stays."""
    _leg_file(tmp_path, hotspot=leg)
    _ledger, path, _store = _synced(tmp_path, date(2026, 7, 20), _Clocks())
    assert path.usage_period_start == "2026-08-01", (
        "missing/corrupt previous_usage_gb still took period back to " + path.usage_period_start
    )
    assert path.usage_gb == pytest.approx(2.0)


def test_a_leg_unplugged_when_the_date_arrives_is_taken_back_when_it_returns(tmp_path):
    """The phone is absent from the roll that first sees the stamp, so that
    roll does not have to visit it. When the phone is plugged back in, August
    is taken back and July's 3.0 is added to the 2.0 once.
    """
    _leg_file(
        tmp_path,
        phone={
            "usage_gb": 2.0,
            "period_start": "2026-08-01",
            "previous_usage_gb": 3.0,
            "previous_period_start": "2026-07-01",
        },
        eth={"usage_gb": 1.0, "period_start": "2026-07-01"},
    )
    clock, today = FakeClock(), FrozenToday(date(2026, 7, 20))
    clocks = _Clocks()
    clocks.stamp = None
    store = UsageStore(
        tmp_path,
        clock=clock,
        today=today,
        ntp_stamp=clocks.ntp_stamp,
        wall_clock=clocks.wall_clock,
        boot_clock=clocks.boot_clock,
    )
    ledger = UsageLedger(store, clock=clock)
    eth = PathRuntime(
        name="eth",
        config=PathConfig(name="eth", tier=1, match=PathMatch(type="interface", interface="eth0")),
    )
    ledger.load([eth], {})
    assert store.periods["phone"].period_start == "2026-08-01"

    clocks.stamp = (_WALL, _BOOT)
    ledger.roll([eth], {})
    assert store.periods["phone"].period_start == "2026-08-01", (
        "the unplugged leg was visited before it returned"
    )

    phone = PathRuntime(
        name="phone",
        config=PathConfig(
            name="phone", tier=1, match=PathMatch(type="interface", interface="wwan0")
        ),
    )
    ledger.roll([eth, phone], {})
    assert store.periods["phone"].period_start == "2026-07-01"
    assert store.periods["phone"].usage_gb == pytest.approx(5.0)
    assert phone.usage_gb == pytest.approx(5.0)
    assert store.periods["phone"].previous_usage_gb == 0.0


def test_attack_ntp_stamp_script_cleans_up_temp_file_on_mv_failure(tmp_path):
    """A failed move must remove the temporary file. $1 is also the path here,
    which is what the old script read; the environment variable is what the
    script reads now. Both name the same file so either version is on trial.
    """
    bindir = tmp_path / "bin"
    bindir.mkdir()
    mv_stub = bindir / "mv"
    mv_stub.write_text("#!/bin/sh\nexit 1\n")
    mv_stub.chmod(0o755)
    dest = tmp_path / "out" / "stamp"
    dest.parent.mkdir()
    done = subprocess.run(
        ["sh", str(_STAMP_SH), str(dest)],
        env={
            "PATH": f"{bindir}:/usr/bin:/bin",
            "ACTION": "step",
            "ZIPPIE_NTP_STAMP_PATH": str(dest),
        },
        capture_output=True,
        text=True,
        check=False,
        timeout=5,
    )
    assert done.returncode == 0
    assert list(dest.parent.glob("zippie-ntp-stamp.*.new")) == [], (
        f"leaked temp file on mv failure: {list(dest.parent.iterdir())!r}"
    )
