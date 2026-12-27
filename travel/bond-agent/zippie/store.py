"""Durable per-leg state: what we measured, and what the operator told us.

WHY THIS EXISTS. `usage.json` was READ at startup and never written - the file
did not exist on the live router and /var/lib/zippie was empty. So usage_gb
reset to zero on every restart, which means monthly_cap_gb and over_soft_limit
could never fire: the counter never survived long enough to approach a cap.
Data caps were decorative.

TWO STORES, DELIBERATELY SEPARATE.

`usage.json` is MEASURED - bytes this agent counted. It is rewritten
constantly and is safe to lose: worst case a month's accounting restarts.

It also carries the PERIOD each counter belongs to. Without that the counter
only ever grew, so "monthly usage" meant "usage since the file was first
written" - and because `over_soft_limit` feeds the policy's cost ranking, a leg
that crossed its cap was demoted permanently, by an accounting artifact rather
than by any real plan state. The period lives beside the counter (rather than
in legs.json, or in a running timer) because the router is powered off far more
than it is on: the boundary has to be noticed by the next START, not by a loop
that was not running when it passed.

`legs.json` is TOLD - what a human typed. Carrier, plan name, the cap the
provider CLAIMS as opposed to the bytes we counted, and any deliberate
override of tier, weight or throughput. Losing it means losing something
nobody can recompute, so it is never written by the same code path that
writes counters, and never overwritten wholesale by the agent.

JSON RATHER THAN SQLITE because the router's python3 has no sqlite3 module -
verified on the GL-MT3000, where `import sqlite3` raises. JSON is also
inspectable over ssh with cat, which on a device in a car matters more than
query power.

NOT THE CONFIG FILE. zippie.toml stays the source of truth for IDENTITY -
names, interface matches, keys - because those are the things that must not be
silently rewritten by a program. This store holds what CHANGES.
"""

from __future__ import annotations

import calendar
import fcntl
import json
import logging
import math
import os
import socket
import tempfile
import threading
import time
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date, timedelta
from pathlib import Path
from typing import IO, Any

from zippie.models import CostClass
from zippie.transport import LINK_BYTES_DEFINITION

log = logging.getLogger(__name__)

# Usage is flushed at most this often. A router runs from flash, and rewriting
# a file every control tick (500ms) would be a wear problem for no benefit -
# the counter is an estimate either way.
FLUSH_INTERVAL_S = 60.0


def _atomic_write(path: Path, payload: str) -> None:
    """Write via a temp file and rename.

    A router in a car loses power without warning. A partial write to the file
    holding the operator's plan metadata would be worse than no file at all,
    because the agent would parse whatever survived and carry on with it.
    rename() within one filesystem is atomic, so a reader sees either the old
    file or the new one and never a half-written one.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=f".{path.name}.")
    try:
        with os.fdopen(fd, "w") as fh:
            fh.write(payload)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except Exception:
        # Leave no debris a later run would mistake for real state.
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def refuse_unstorable(field: str, value: Any) -> None:
    """Refuse a value that would be persisted and then break every reader.

    The store writes BEFORE the agent applies (BondAgent.set_leg_fields), on
    purpose, so a value that parses as JSON but cannot be coerced later is not
    refused once - it comes back from legs.json on every control tick and at
    every start, and nothing rewrites it. Python's json accepts `1e999`,
    `Infinity` and `NaN`, and `int(float("inf"))` raises OverflowError, which
    apply_leg_overrides did not catch: one PUT with `{"weight": 1e999}` would
    have ended every later control pass at the override step, on a router whose
    only route to the fix is the agent.

    Only JSON scalars are storable. No field here takes a table or a list, and a
    value nobody can coerce is refused at the one moment a human is looking.
    """
    if value is None or isinstance(value, (bool, str)):
        return
    if isinstance(value, (int, float)):
        if isinstance(value, float) and not math.isfinite(value):
            raise ValueError(f"{field} must be a finite number, got {value!r}")
        return
    raise ValueError(
        f"{field} must be a number, text, true/false or null, not {type(value).__name__}"
    )


#: The cycle day used when nobody has said otherwise. 1 makes the period a
#: plain calendar month, which is what an unconfigured leg gets.
DEFAULT_BILLING_DAY = 1

#: A wall clock reading earlier than this is BROKEN, not history.
#:
#: Rollover is the one piece of this file that trusts the wall clock, and a
#: router is the worst place to do that: it has no reason to know the date
#: until NTP answers, and NTP needs the very uplink this agent is still
#: bringing up. A boot that reads 1970 (or a firmware build date) would compute
#: "the current period" as something decades before the stored one.
#:
#: Two guards beside the trusted date (#842), and this is the second one. `roll`
#: only ever moves FORWARD, so a backwards clock cannot roll anything on its own.
#: This floor covers the case the forward-only rule cannot: a counter file with no
#: period recorded yet, where a 1970 reading would be ADOPTED as the period start
#: - it can hold for as long as it likes - and would then roll, discarding a real
#: month, the moment the clock corrected itself.
#:
#: Dated to before this code shipped, so it can only ever reject a clock that
#: is obviously wrong rather than a date that is merely older than expected.
CLOCK_SANITY_FLOOR = date(2025, 1, 1)

#: How long the wall date must have held, over how many checks, before a NEW
#: period may begin on its word alone (#842).
#:
#: The floor above only rejects dates that are obviously wrong. A date that is
#: merely AHEAD - a glitch that puts tomorrow's date on the wall for one tick -
#: passes the floor and, before this gate, rolled the counter into a period
#: that had not begun; when the clock came back, the forward-only rule never
#: rolled back, and the true count of the month stayed hidden until that date
#: arrived. So a boundary decision now needs a trusted date.
#:
#: Trust is the SAME date seen on DATE_TRUST_MIN_CHECKS checks spanning at
#: least DATE_TRUST_HOLD_S of monotonic time, OR a time-server stamp whose two
#: clocks still agree (see `ntp_stamp_trusts`). `held_since` is anchored at the
#: first sighting of the date within this process, which is always at or after
#: the process start, so a window that spans the hold also spans that much
#: running time. A real month change begins that much later and loses no bytes
#: by it; a one-tick glitch pays it never. The hold alone never takes a future
#: period back: that needs the stamp, because a month-behind clock and a clock
#: that ran ahead leave the same file.
DATE_TRUST_HOLD_S = 180.0
DATE_TRUST_MIN_CHECKS = 3
#: How far (wall - boot) may differ from the stamp before the date is not the
#: one recorded when the time client last said it was synced.
#:
#: /proc/uptime and the wall clock share one kernel timekeeper (the first is
#: CLOCK_BOOTTIME, the second CLOCK_REALTIME). A frequency correction moves
#: both, so the difference does not grow with uptime. It changes when the wall
#: clock is stepped, and by the gap between the two reads. Two seconds covers
#: that gap and a one-second leap, and is far under a day. The client's own
#: step rewrites the stamp after it sets the clock, so that step matches again.
DATE_TRUST_STAMP_BOUND_S = 2.0
#: Gone after a boot: /var/run is emptied, so a stamp cannot outlive its boot.
NTP_STAMP_PATH = Path("/var/run/zippie-ntp-stamp")


def boot_seconds() -> float | None:
    """Seconds since boot, the same clock the stamp script reads from /proc/uptime."""
    try:
        raw = Path("/proc/uptime").read_text().split()[0]
        value = float(raw)
    except (OSError, ValueError, IndexError):
        return None
    if not math.isfinite(value) or value < 0:
        return None
    return value


def read_ntp_stamp(path: Path = NTP_STAMP_PATH) -> tuple[float, float] | None:
    """Wall seconds and boot seconds from the stamp file, or None.

    Missing, unreadable, or not two finite numbers means there is no stamp.
    That is today's behaviour, not an error the caller can treat as success.
    """
    try:
        text = path.read_text()
    except OSError:
        return None
    parts = text.split()
    if len(parts) != 2:
        return None
    try:
        wall_s, boot_s = float(parts[0]), float(parts[1])
    except ValueError:
        return None
    if not math.isfinite(wall_s) or not math.isfinite(boot_s) or wall_s < 0 or boot_s < 0:
        return None
    return wall_s, boot_s


def ntp_stamp_trusts(
    wall_now: float,
    boot_now: float,
    stamp: tuple[float, float] | None,
    bound: float = DATE_TRUST_STAMP_BOUND_S,
) -> bool:
    """True when the stamp and the running clocks name one unmoved setting.

    (wall now - boot now) and (wall stamp - boot stamp) differ by the amount
    the wall clock was moved after the stamp. A missing stamp, or a difference
    outside `bound`, is not trusted.

    Boot time does not go backwards inside one boot, so a stamp ahead of the
    running boot clock by any amount is not this boot. The wall stamp is whole
    seconds (`date +%s`) and keeps `bound`.
    """
    if stamp is None or not math.isfinite(wall_now) or not math.isfinite(boot_now):
        return False
    if boot_now < 0 or wall_now < 0:
        return False
    wall_s, boot_s = stamp
    if boot_s > boot_now or wall_s > wall_now + bound:
        return False
    delta = (wall_now - boot_now) - (wall_s - boot_s)
    return abs(delta) < bound


def _today() -> date:
    """Local calendar date.

    LOCAL, not UTC, and spelled out via localtime() rather than left to a
    naive datetime so the choice is visible: a billing day is a thing a human
    read off a carrier bill, and "the 14th" means the 14th where they are. The
    few hours of skew this puts on a boundary do not matter to a counter that
    is an estimate of bytes in the first place.
    """
    tm = time.localtime()
    return date(tm.tm_year, tm.tm_mon, tm.tm_mday)


def sane_billing_day(value: Any) -> int:
    """A hand-typed cycle day, clamped into a day-of-month.

    legs.json is hand-edited and also written by the phone app, so this takes
    anything: "14", 14, None, "the 14th". Unreadable becomes the default rather
    than an exception, because the alternative is an accounting field taking
    the bond down.

    A number OUT OF RANGE is clamped rather than discarded, so there is no
    cliff where 31 means the end of the month and 32 jumps to the start of it.
    The clamp to the month's own length happens later, in period_start.
    """
    try:
        day = int(value)
    except (TypeError, ValueError):
        return DEFAULT_BILLING_DAY
    return min(31, max(1, day))


def period_start(today: date, billing_day: Any = DEFAULT_BILLING_DAY) -> date:
    """First day of the billing period containing `today`.

    THE PERIOD MODEL, AND WHY IT IS THIS ONE.

    A cap is not a property of the calendar, it is a property of a PLAN: the
    carrier zeroes the allowance on a cycle day, and every one of these caps
    was typed in from a carrier's own bill. Reset on the 1st when the plan
    resets on the 14th and the counter feeding `over_soft_limit` describes a
    window the carrier has never heard of - up to half a month of usage
    attributed to the wrong period, in the direction that demotes a leg that
    actually has allowance left.

    This is ONE model, not two. A calendar month is the billing cycle whose day
    is 1, which is what a leg gets when no `billing_day` is set - so the simple
    case needs no configuration and costs no extra code path.

    The day is CLAMPED to the length of the month rather than skipped: a cycle
    day of 31 lands on the 28th in February. Skipping would leave February with
    no boundary at all, which is a month of usage silently accruing into
    January's total.
    """
    day = sane_billing_day(billing_day)
    start_here = min(day, calendar.monthrange(today.year, today.month)[1])
    if today.day >= start_here:
        return date(today.year, today.month, start_here)
    year, month = (today.year - 1, 12) if today.month == 1 else (today.year, today.month - 1)
    return date(year, month, min(day, calendar.monthrange(year, month)[1]))


def _parse_date(value: str) -> date | None:
    """An ISO date from the state file, or None if it is not one.

    None means "no usable anchor", which the caller treats as adopt-do-not-
    zero. A file someone hand-edited into nonsense must not read as a boundary
    crossing.
    """
    if not value:
        return None
    try:
        return date.fromisoformat(str(value))
    except (TypeError, ValueError):
        return None


@dataclass
class LegUsage:
    """One leg's counter plus the boundary it is being counted against.

    `period_start` is the ANCHOR, and it is persisted for one reason: the
    router is off more than it is on. A rollover that only fires while the
    process is running never fires at all on a device that is powered down
    across the 1st of the month - which is every month. Storing the period the
    counter belongs to means the next START can see it is stale, whether that
    start is a second later or a season later.

    Empty `period_start` means "not established yet" - a counter written before
    this existed, or one flushed by a caller that never rolled. It is adopted
    into the current period rather than zeroed: the bytes were really measured,
    and there is no evidence of which period they belong to.
    """

    usage_gb: float = 0.0
    period_start: str = ""
    previous_usage_gb: float = 0.0
    previous_period_start: str = ""
    #: False when the file named a previous period but its count was missing
    #: or not a number. A recorded zero is True: zero is a count.
    previous_count_known: bool = False
    #: The count when a date past this period was first seen, while no such date is
    #: trusted yet (#842). In the file too, so that a restart keeps the split.
    pending_usage_gb: float | None = None


def _stored_gb(raw: Any) -> float:
    """A count from the file. Python's json also reads NaN and Infinity, and a leg
    that starts from one of those never counts again."""
    gb = float(raw)
    if not math.isfinite(gb) or gb < 0:
        raise ValueError(f"not a count: {raw!r}")
    return gb


def _file_entry(usage_gb: float, rec: LegUsage | None) -> dict[str, Any]:
    """One leg as `usage.json` holds it."""
    entry: dict[str, Any] = {"usage_gb": round(usage_gb, 4)}
    if rec is not None and rec.period_start:
        # The anchor the next start compares against. Omitted when
        # unknown rather than invented, so a caller that never rolled
        # writes a file that says so instead of one asserting a
        # boundary nothing checked.
        entry["period_start"] = rec.period_start
        if rec.previous_period_start:
            # LAST PERIOD'S TOTAL, kept because "why was this leg
            # demoted last month" has no answer once the counter is
            # zeroed, and a cap alert nobody can explain afterwards
            # gets ignored. A count that was missing or damaged is not
            # written back as zero.
            if rec.previous_count_known:
                entry["previous_usage_gb"] = round(rec.previous_usage_gb, 4)
            entry["previous_period_start"] = rec.previous_period_start
        if rec.pending_usage_gb is not None:
            entry["pending_usage_gb"] = round(rec.pending_usage_gb, 4)
    return entry


class UsageStore:
    """Measured bytes per leg, surviving restarts, counted per billing period."""

    def __init__(
        self,
        state_dir: str | Path,
        clock=time.monotonic,
        today=_today,
        ntp_stamp=None,
        wall_clock=None,
        boot_clock=None,
    ) -> None:
        self.path = Path(state_dir) / "usage.json"
        self._clock = clock
        # The time-server stamp and the two clocks it is compared with.
        # Injected so a test can show a synced router, a moved clock, or no
        # file, without touching the machine's own /proc/uptime.
        self._ntp_stamp = ntp_stamp if ntp_stamp is not None else read_ntp_stamp
        self._wall_clock = wall_clock if wall_clock is not None else time.time
        self._boot_clock = boot_clock if boot_clock is not None else boot_seconds
        # TWO CLOCKS, DELIBERATELY. `clock` is monotonic and paces the flush -
        # it must not jump when NTP steps the time. `today` is the wall
        # calendar and is the only thing that can answer "which billing period
        # is this". Injected so a boundary test can freeze it: a test that
        # pinned the boundary against the real clock would flake on the one
        # edge it exists to cover.
        self._today = today
        # None, not 0.0. A zero would compare as "flushed at time zero", which
        # on a monotonic clock that also starts near zero means the FIRST write
        # is suppressed for a full interval - and on a router that reboots more
        # often than that, the first write is the only one that ever matters.
        self._last_flush: float | None = None
        self._dirty = False
        #: Period bookkeeping per leg, kept beside the counter the caller owns.
        self.periods: dict[str, LegUsage] = {}
        self._clock_warned = False
        # The date-trust gate (#842): which date has been seen, since when
        # (monotonic), and over how many checks. None means "no date seen yet
        # in this process"; a date that was never seen cannot have held.
        self._held_date: date | None = None
        self._held_since: float | None = None
        self._held_checks = 0
        self._untrusted_logged = False
        self._stamp_rejected_logged = False
        # Legs whose previous period could not be placed, already logged once.
        self._unplaced_previous_logged: set[str] = set()

    def load(self, billing_days: dict[str, Any] | None = None) -> dict[str, float]:
        """Usage by leg name, FOR THE CURRENT PERIOD. Missing means zero.

        Rolls on the way out, which is what makes a router that was switched
        off across the boundary come back with a fresh month rather than last
        month's total. This is the only reset that ever fires in practice.

        A corrupt file is NOT fatal. Refusing to start because a counter file
        went bad would take the bond down over accounting, which is the wrong
        trade on a device someone is relying on for connectivity.
        """
        self.periods = {}
        try:
            raw = json.loads(self.path.read_text())
        except FileNotFoundError:
            return {}
        except (OSError, ValueError) as exc:
            log.warning("usage.json unreadable (%s); starting from zero", exc)
            return {}
        if not isinstance(raw, dict):
            return {}
        stored_definition = raw.get("bytes_definition")
        if stored_definition != LINK_BYTES_DEFINITION:
            # A changeover in what the counter MEANS (#183). The bytes were
            # really measured; what changed is the ruler, so the counters are
            # adopted, not zeroed - zeroing would let a capped leg blow past
            # its carrier allowance on a definition change alone. Loud,
            # because a month that mixes two definitions reads wrong against
            # a carrier bill, and the next flush records the new definition
            # in the file itself.
            log.warning(
                "usage.json was accumulated under byte-counting definition %r; "
                "this build counts %r. Adopting the counters; the file will "
                "record the new definition on the next flush.",
                stored_definition or "v1-payload-only (pre-#183)",
                LINK_BYTES_DEFINITION,
            )
        out: dict[str, float] = {}
        legs = raw.get("legs")
        for name, v in (legs if isinstance(legs, dict) else {}).items():
            try:
                gb = _stored_gb(v.get("usage_gb", 0.0) if isinstance(v, dict) else v)
            except (TypeError, ValueError):
                continue
            key = str(name)
            rec = LegUsage(usage_gb=gb)
            if isinstance(v, dict):
                rec.period_start = str(v.get("period_start") or "")
                rec.previous_period_start = str(v.get("previous_period_start") or "")
                # A recorded zero is a count. A missing or damaged previous count
                # is not a zero: taking the period back on it would invent one.
                if "previous_usage_gb" in v:
                    try:
                        rec.previous_usage_gb = _stored_gb(v["previous_usage_gb"])
                        rec.previous_count_known = True
                    except (TypeError, ValueError):
                        rec.previous_count_known = False
                if "pending_usage_gb" in v:
                    try:
                        rec.pending_usage_gb = _stored_gb(v["pending_usage_gb"])
                    except (TypeError, ValueError):
                        # A damaged split reads as zero: then all of the count
                        # opens the new period, which errs on the side of the cap.
                        rec.pending_usage_gb = 0.0
            self.periods[key] = rec
            out[key] = gb
        return self.roll(out, billing_days=billing_days)

    def _time_server_trusted(self) -> bool:
        """The stamp's two clocks still match the running ones."""
        try:
            stamp = self._ntp_stamp()
        except OSError:
            stamp = None
        if stamp is None:
            return False
        try:
            wall_now = float(self._wall_clock())
            boot_now = self._boot_clock()
        except (OSError, TypeError, ValueError):
            boot_now = None
            wall_now = float("nan")
        if boot_now is None:
            self._log_stamp_rejected()
            return False
        try:
            trusted = ntp_stamp_trusts(wall_now, float(boot_now), stamp)
        except (TypeError, ValueError):
            trusted = False
        if trusted:
            return True
        self._log_stamp_rejected()
        return False

    def _log_stamp_rejected(self) -> None:
        if self._stamp_rejected_logged:
            return
        log.warning(
            "time-server stamp does not match the running clocks; the date is not trusted from it"
        )
        self._stamp_rejected_logged = True

    def _log_previous_unplaced(self, name: str, start: date, stored: date, rec: LegUsage) -> None:
        """Once per leg. The file is left as it is, so the next tick would say it again."""
        if name in self._unplaced_previous_logged:
            return
        self._unplaced_previous_logged.add(name)
        log.warning(
            "leg %s: trusted date %s cannot place previous period %r of future "
            "period %s; the usage file is left as it is",
            name,
            start.isoformat(),
            rec.previous_period_start,
            stored.isoformat(),
        )

    def _take_future_period_back(
        self,
        name: str,
        rec: LegUsage,
        gb: float,
        start: date,
        stored: date,
    ) -> float | None:
        """Bring a period that begins after today back to the present one.

        The previous count is added only when that previous period IS the
        present one. An older previous period stays what it is, and the
        present period keeps the count it already has. A previous period that
        is present but cannot be read leaves the file alone.

        An empty previous period means there is nothing to add. The period
        moves back to the present one and keeps the count it already has.
        Two routers' files are not merged, and a missing previous count is
        not treated as zero from somewhere else.
        """
        previous = _parse_date(rec.previous_period_start)
        if not rec.previous_period_start:
            log.info(
                "leg %s: trusted date %s moves future period %s to %s; "
                "there is no previous period, so %.3f GB stays and nothing is added",
                name,
                start.isoformat(),
                stored.isoformat(),
                start.isoformat(),
                gb,
            )
            rec.pending_usage_gb = None
            rec.period_start = start.isoformat()
            rec.usage_gb = gb
            self._dirty = True
            return gb
        placeable = previous is not None and rec.previous_count_known and previous <= start
        if not placeable:
            self._log_previous_unplaced(name, start, stored, rec)
            return None
        if previous < start:
            log.info(
                "leg %s: trusted date %s moves future period %s to %s; previous "
                "period %s is older, so %.3f GB stays and %.3f GB is not added",
                name,
                start.isoformat(),
                stored.isoformat(),
                start.isoformat(),
                previous.isoformat(),
                gb,
                rec.previous_usage_gb,
            )
            rec.pending_usage_gb = None
            rec.period_start = start.isoformat()
            rec.usage_gb = gb
            self._dirty = True
            return gb
        total = rec.previous_usage_gb + gb
        if not math.isfinite(total) or total < 0:
            self._log_previous_unplaced(name, start, stored, rec)
            return None
        log.info(
            "leg %s: trusted date %s takes back future period %s; %.3f GB of the "
            "previous period added to %.3f GB already in it",
            name,
            start.isoformat(),
            stored.isoformat(),
            rec.previous_usage_gb,
            gb,
        )
        rec.previous_usage_gb = 0.0
        rec.previous_period_start = ""
        rec.previous_count_known = False
        rec.pending_usage_gb = None
        rec.usage_gb = total
        rec.period_start = start.isoformat()
        self._dirty = True
        return total

    def roll(
        self,
        usage: dict[str, float],
        billing_days: dict[str, Any] | None = None,
    ) -> dict[str, float]:
        """Bring counters into the CURRENT period. Returns what they should be.

        THE SINGLE BOUNDARY. Startup calls it through `load`, and the control
        loop calls it every tick, so a process that happens to be running
        across midnight on the cycle day rolls too. Both are the same function
        because two implementations of a month boundary is two chances to get
        one of them wrong, and the one that fires rarely is the one nobody
        notices is broken.

        Values come from the CALLER's live counters, never from the file. That
        distinction matters: re-reading the file mid-run is exactly how a
        30 MB transfer once got recorded as 100 KB, and the only value this
        can hand back that the caller did not already hold is a zero at a real
        boundary.

        FORWARD ONLY. A clock that reads earlier than the recorded period start
        is a wrong clock, not a new period, and rolling on it would discard a
        real month.

        THE DATE MUST BE TRUSTED (#842). The floor above rejects dates that
        are obviously wrong; a date that is merely AHEAD passes it, and a roll
        on such a date starts a period that has not begun - one the
        forward-only rule can never leave again. So a boundary now fires only
        once the date is trusted: the same date seen over several checks for
        some minutes of running time (DATE_TRUST_HOLD_S, DATE_TRUST_MIN_CHECKS),
        or a time-server stamp whose two clocks still agree. Until then this
        returns the caller's counters untouched, and says once in the log that
        it is doing so.

        A stored period in the future is taken back only from that stamp, never
        from the hold, and only when that period begins after today. The
        previous count is added only when its period is the present one. An
        older previous period is left as it is. An empty previous period moves
        the stored period back and keeps its count. The hold and a month-behind
        clock leave the same file, and the hold must not spend it.

        The bytes counted during that hold are not lost: the count at the first
        sight of a date past the old period is kept, in the file too, and only that
        much closes the old one. If the next boundary comes before any date was
        trusted, the month between has no record of its own: what it counted opens
        the new period. That can only count too much against a cap, never too little.
        """
        today = self._today()
        if today < CLOCK_SANITY_FLOOR:
            if not self._clock_warned:
                # Once. This is called twice a second.
                log.warning(
                    "wall clock reads %s, before this agent existed - usage periods "
                    "are frozen until it is corrected (NTP has probably not answered yet)",
                    today.isoformat(),
                )
                self._clock_warned = True
            return dict(usage)
        self._clock_warned = False

        days = billing_days or {}
        now = self._clock()
        if today != self._held_date:
            # A date that just appeared (including the very first one this
            # process has seen) has held for nothing yet.
            self._held_date = today
            self._held_since = now
            self._held_checks = 1
            self._untrusted_logged = False
        else:
            self._held_checks += 1
        held = (
            self._held_checks >= DATE_TRUST_MIN_CHECKS
            and (now - self._held_since) >= DATE_TRUST_HOLD_S  # type: ignore[operator]
        )
        server = self._time_server_trusted()
        # The hold opens a new period. Only the stamp takes a future one back.
        trusted = held or server
        for name, gb in usage.items():
            rec = self.periods.get(name)
            stored = _parse_date(rec.period_start) if rec is not None else None
            if stored is None:
                continue
            start = period_start(today, days.get(name, DEFAULT_BILLING_DAY))
            if start > stored:
                # Once, whatever period the date names: every such date lies after the
                # stored period, and a clock may be corrected from one to another.
                if rec.pending_usage_gb is None:
                    rec.pending_usage_gb = gb
                    self._dirty = True
            elif trusted and rec.pending_usage_gb is not None:
                # The date that would have opened it was wrong. One step back is not
                # enough to say so: a clock may cross midnight twice.
                rec.pending_usage_gb = None
                self._dirty = True
        if not trusted:
            if not self._untrusted_logged:
                deferred = any(
                    (stored := _parse_date(rec.period_start)) is not None
                    and period_start(today, days.get(name, DEFAULT_BILLING_DAY)) > stored
                    for name, rec in self.periods.items()
                )
                if deferred:
                    # Once per episode. A held-back boundary that logs nothing
                    # looks, from the outside, exactly like a hang.
                    log.warning(
                        "wall date %s is not trusted yet (no time server known, the date "
                        "has not held for %d seconds over %d checks) - a stored period "
                        "would roll, and that waits until the date proves itself",
                        today.isoformat(),
                        int(DATE_TRUST_HOLD_S),
                        DATE_TRUST_MIN_CHECKS,
                    )
                    self._untrusted_logged = True
            return dict(usage)
        self._untrusted_logged = False

        out = dict(usage)
        for name, gb in usage.items():
            rec = self.periods.get(name)
            if rec is None:
                rec = LegUsage()
                self.periods[name] = rec
            rec.usage_gb = gb
            start = period_start(today, days.get(name, DEFAULT_BILLING_DAY))
            stamp = start.isoformat()
            stored = _parse_date(rec.period_start)
            if stored is None:
                # ADOPTED, NOT ZEROED. These bytes were really measured; what
                # is missing is which period they belong to, and guessing
                # "this one" keeps a real number while guessing "none" throws
                # away the accounting the caps are about to be judged on.
                # Loud, because on the live router this is the one-time
                # migration of a counter that has been running since it was
                # first written.
                if rec.period_start:
                    log.warning(
                        "leg %s: unreadable period_start %r; adopting %s",
                        name,
                        rec.period_start,
                        stamp,
                    )
                else:
                    log.info(
                        "leg %s: %.3f GB has no period recorded; adopting it into "
                        "the period starting %s rather than discarding it",
                        name,
                        gb,
                        stamp,
                    )
                rec.period_start = stamp
                continue
            if start <= stored:
                # A period is in the future only when it begins after today.
                # start < stored is also true when the billing day, the leg's
                # name, or the time zone moves the computed start backward
                # under a date that is already true. The hold is not enough
                # either: a month-behind clock leaves the same file, and
                # taking the count back on that one spends the running month.
                if server and stored > today:
                    taken = self._take_future_period_back(name, rec, gb, start, stored)
                    if taken is not None:
                        out[name] = taken
                continue
            # What was counted while the date proved itself belongs to the new
            # period, so only the count from before that date closes the old one.
            before = gb if rec.pending_usage_gb is None else min(rec.pending_usage_gb, gb)
            rec.pending_usage_gb = None
            rec.previous_usage_gb = before
            rec.previous_period_start = rec.period_start
            rec.previous_count_known = True
            rec.usage_gb = gb - before
            rec.period_start = stamp
            out[name] = rec.usage_gb
            log.info(
                "leg %s: usage period rolled %s -> %s; %.3f GB kept as the previous period",
                name,
                rec.previous_period_start,
                stamp,
                rec.previous_usage_gb,
            )
        # A count whose period ended more than one period ago is over (#843):
        # its own period passed, then the one after it did, and the link never
        # came back. Dropped from the bookkeeping here, from the file at the
        # next flush - otherwise the record of every link ever seen grows for
        # the life of the process. A leg that IS present is never touched:
        # its anchor is this period's, and if it somehow were not, dropping
        # the only record of its month would be the wrong answer to a bug.
        for name, rec in list(self.periods.items()):
            if name in usage:
                continue
            day = days.get(name, DEFAULT_BILLING_DAY)
            current = period_start(today, day)
            stored = _parse_date(rec.period_start)
            if stored is None:
                # It came and left before the date was trusted. Dated now, so
                # that its count can end like every other one.
                rec.period_start = current.isoformat()
                continue
            if stored < period_start(current - timedelta(days=1), day):
                del self.periods[name]
                log.info(
                    "leg %s: dropped the count of period %s - its period and the one "
                    "after it are over",
                    name,
                    stored.isoformat(),
                )
        return out

    def note(self, name: str, usage_gb: float) -> None:
        """Keep a leg's running count here too, as it grows (#843).

        A link can leave at any moment, also before the date is trusted. This
        record is then all that is left of what it used.
        """
        self.periods.setdefault(name, LegUsage()).usage_gb = usage_gb
        self._dirty = True

    def mark_dirty(self) -> None:
        self._dirty = True

    def maybe_flush(self, usage: dict[str, float], *, force: bool = False) -> bool:
        """Write if enough time has passed, or if forced (shutdown).

        Returns whether it wrote, so a caller can log or count it.
        """
        now = self._clock()
        if not force:
            if not self._dirty:
                return False
            if self._last_flush is not None and (now - self._last_flush) < FLUSH_INTERVAL_S:
                return False
        legs: dict[str, dict[str, Any]] = {}
        for k, v in usage.items():
            legs[k] = _file_entry(v, self.periods.get(k))
        # A link that has left keeps its count here until its period and the
        # one after it are over (#843). The caller only knows the links that
        # are there now; writing only those would erase a departed link's
        # month at the next flush, and the restart after it would send a
        # capped phone back to zero in the middle of its plan.
        for k, rec in self.periods.items():
            if k not in legs:
                legs[k] = _file_entry(rec.usage_gb, rec)
        payload = json.dumps(
            {
                "version": 2,
                # Which ruler the counters were measured with (#183). A reader
                # comparing against a carrier bill has to know whether the
                # IPv4+UDP headers are in the number.
                "bytes_definition": LINK_BYTES_DEFINITION,
                "legs": legs,
            },
            indent=2,
        )
        try:
            _atomic_write(self.path, payload)
        except OSError as exc:
            # Losing a counter write must not kill the agent.
            log.warning("could not write usage.json: %s", exc)
            return False
        self._last_flush = now
        self._dirty = False
        return True


class LegStore:
    """Operator-entered metadata and overrides, per leg.

    EVERYTHING HERE IS OPTIONAL AND EVERYTHING HERE WINS. A value present in
    this file overrides the same field in zippie.toml, because it is the more
    recent human decision - "the provider says the cap is 15 GB, not the 5 you
    configured" is exactly the case this exists for.

    Absent keys change nothing. That is what makes the file safe to hand-edit:
    you write only what you mean to change.
    """

    #: Fields an operator may override. Deliberately a whitelist - an arbitrary
    #: key would let a typo silently shadow config, and there is no schema
    #: check on a hand-edited file.
    OVERRIDABLE = {
        "tier",
        "priority",
        "weight",
        "max_kbps",
        "monthly_cap_gb",
        "cost_class",
        "label",
        "enabled",
    }
    #: The carrier's cycle day. NOT descriptive and not overridable: nothing
    #: copies it onto a leg's config, but it decides which billing period usage
    #: is counted against and therefore when a cap - and the demotion behind it
    #: - resets. Read by BondAgent._billing_days, which falls back to
    #: PathConfig.billing_day when this file has none.
    CYCLE = frozenset({"billing_day"})
    #: Descriptive only. Never affects routing; exists so the dashboard can be
    #: accurate about what a leg actually IS. Shown in place of the matching
    #: PathConfig field when present.
    DESCRIPTIVE = {"carrier", "plan_name", "plan_type", "expected_kbps", "notes"}

    def __init__(self, state_dir: str | Path) -> None:
        self.path = Path(state_dir) / "legs.json"
        self._cache_lock = threading.Lock()
        self._cache_key: tuple[int, int, int] | None = None
        self._cache_data: dict[str, dict[str, Any]] | None = None

    @staticmethod
    def _clone_legs(legs: dict[str, dict[str, Any]]) -> dict[str, dict[str, Any]]:
        return {k: dict(v) if isinstance(v, dict) else v for k, v in legs.items()}

    def _clear_cache(self) -> None:
        with self._cache_lock:
            self._cache_key = None
            self._cache_data = None

    def load(self) -> dict[str, dict[str, Any]]:
        try:
            with self.path.open("r", encoding="utf-8") as fh:
                st = os.fstat(fh.fileno())
                key = (st.st_mtime_ns, st.st_size, st.st_ino)
                with self._cache_lock:
                    if self._cache_key == key and self._cache_data is not None:
                        return self._clone_legs(self._cache_data)
                raw = json.load(fh)
        except FileNotFoundError:
            self._clear_cache()
            return {}
        except (OSError, ValueError) as exc:
            # Loud, because unlike usage this is unrecoverable human input and
            # silently ignoring it would apply the wrong caps.
            self._clear_cache()
            log.error("legs.json unreadable (%s); OVERRIDES ARE NOT APPLIED", exc)
            return {}

        legs = raw.get("legs") if isinstance(raw, dict) else None
        parsed = legs if isinstance(legs, dict) else {}
        # Validate once per file revision, before caching. An invalid entry
        # must also leave automatic cost detection enabled on a repeater.
        for name, entry in parsed.items():
            if isinstance(entry, dict) and "cost_class" in entry:
                try:
                    CostClass(entry["cost_class"])
                except ValueError:
                    del entry["cost_class"]
                    log.warning("leg %s: ignoring invalid cost_class in legs.json", name)
        cached = self._clone_legs(parsed)
        with self._cache_lock:
            self._cache_key = key
            self._cache_data = cached
        return self._clone_legs(cached)

    def save(self, legs: dict[str, dict[str, Any]]) -> None:
        self._clear_cache()
        _atomic_write(self.path, json.dumps({"version": 1, "legs": legs}, indent=2))
        self._clear_cache()

    def update(self, name: str, fields: dict[str, Any]) -> dict[str, Any]:
        """Merge fields into one leg's entry and persist. Returns the entry.

        Read-modify-write rather than replace, so editing the cap does not drop
        the carrier someone typed last week.
        """
        allowed = self.OVERRIDABLE | self.CYCLE | self.DESCRIPTIVE
        unknown = set(fields) - allowed
        if unknown:
            raise ValueError(f"unknown field(s): {sorted(unknown)}")
        for k, v in fields.items():
            refuse_unstorable(k, v)
            if k == "cost_class" and v is not None:
                try:
                    CostClass(v)
                except ValueError as exc:
                    raise ValueError(f"unknown cost_class: {v!r}") from exc
        legs = self.load()
        entry = dict(legs.get(name) or {})
        for k, v in fields.items():
            if v is None:
                entry.pop(k, None)  # explicit null clears an override
            else:
                entry[k] = v
        legs[name] = entry
        self.save(legs)
        return entry


class HomeAddressStore:
    """The last home address that resolved, kept across reboots.

    WHY THIS IS ON DISK AND NOT JUST IN MEMORY. Resolving the home endpoint
    needs DNS; DNS needs internet; internet needs a carrying leg; and a leg only
    earns weight once the transport's keepalives are ANSWERED by the home end -
    which cannot happen until something knows where to send them. A process that
    starts with an empty cache and no uplink can never break that circle.

    That is not theoretical. Measured on the travel router 2026-08-16 with a phone as the only
    uplink: the router booted, the phone announced itself twelve times over four
    minutes, the transport link came up - and `logread | grep "home endpoint"`
    was EMPTY for the whole boot, because that line only prints on a successful
    resolve. Every leg sat at weight 0 for three and a half minutes and the
    router never reached the internet. Every previous success had a warm cache
    from before the restart; a cold boot is the one case that never does.

    A STALE ADDRESS IS WORTH DIALING. The endpoint is dynamic DNS, so this file
    can go wrong - and being wrong costs nothing, because a leg that dials a
    dead address stays down, which is exactly where it already was. Being right,
    which is the overwhelmingly common case, is the difference between a bond
    that forms unattended and one that needs a human. `_resolve_home_ip` already
    argued this policy for its in-memory cache; this only makes it survive the
    power cycle, which is the case where it matters.

    PLAIN TEXT, NOT JSON. One address, read by a human over ssh with cat on a
    device that may be in a car. There is nothing to schema.
    """

    def __init__(self, state_dir: str | Path) -> None:
        self.path = Path(state_dir) / "home-ip"

    def load(self) -> str | None:
        """The persisted address, or None if there isn't a usable one.

        SYNTAX IS CHECKED HERE because this value is handed to the datapath as a
        send target. A truncated write, a hand-edit, or a hostname someone put
        here by mistake must read as "no address" rather than propagate. Whether
        the address is *plausible* (see BondAgent._persist_home_ip on private
        addresses) is policy and lives with the rest of the home-endpoint policy.
        """
        try:
            raw = self.path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return None
        except (OSError, UnicodeDecodeError) as exc:
            log.warning("home-ip unreadable (%s); cold start will need DNS", exc)
            return None
        addr = raw.strip()
        try:
            socket.inet_aton(addr)
        except OSError:
            if addr:
                log.warning("home-ip holds %r, which is not an address - ignoring", addr)
            return None
        # inet_aton accepts "10", "1.2.3" and other short forms as addresses.
        # The datapath needs a dotted quad, so require one explicitly.
        if addr.count(".") != 3:
            log.warning("home-ip holds %r, which is not a dotted quad - ignoring", addr)
            return None
        return addr

    def save(self, addr: str) -> bool:
        """Persist the address. Returns True only if the file actually changed.

        NO-OPS WHEN UNCHANGED, and that guarantee lives here rather than in the
        caller so no caller can lose it. This is flash on a router that boots
        from it, and the address changes at the pace of a dynamic-DNS update -
        rewriting it on a timer would be wear for nothing.
        """
        if self.load() == addr:
            return False
        _atomic_write(self.path, addr + "\n")
        return True


def _is_dotted_ipv4(raw: str) -> bool:
    addr = raw.strip()
    try:
        socket.inet_pton(socket.AF_INET, addr)
    except OSError:
        return False
    return True


# Two seconds in all. Counted, so no clock can stretch it.
_LOCK_TRIES = 40
_LOCK_PAUSE_S = 0.05


class PinnedRoutesStore:
    """Host /32 routes pinned by the agent to home endpoints, persisted on disk (#841)."""

    def __init__(self, state_dir: str | Path) -> None:
        self.path = Path(state_dir) / "pinned-home-routes"
        self._holding = False

    def load_or_none(self) -> list[str] | None:
        """Return deduplicated IPv4 routes, or None if missing, unreadable, or damaged."""
        try:
            raw = self.path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return None
        except (OSError, UnicodeDecodeError) as exc:
            log.warning("pinned-home-routes unreadable (%s)", exc)
            return None
        seen: set[str] = set()
        out: list[str] = []
        invalid = 0
        for line in raw.splitlines():
            addr = line.strip()
            if not addr:
                continue
            if not _is_dotted_ipv4(addr):
                invalid += 1
                log.warning("pinned-home-routes holds %r, not a dotted quad - ignoring", addr)
                continue
            if addr not in seen:
                seen.add(addr)
                out.append(addr)
        if not out and invalid:
            return None
        return out

    def load(self) -> list[str]:
        return self.load_or_none() or []

    def save(self, routes: Iterable[str]) -> bool:
        cleaned: list[str] = []
        seen: set[str] = set()
        for raw in routes:
            addr = raw.strip()
            if _is_dotted_ipv4(addr) and addr not in seen:
                seen.add(addr)
                cleaned.append(addr)
        payload = ("\n".join(cleaned) + "\n") if cleaned else ""
        try:
            existing: str | None = self.path.read_text(encoding="utf-8")
        except (FileNotFoundError, OSError, UnicodeDecodeError):
            existing = None
        if existing == payload:
            return False
        _atomic_write(self.path, payload)
        return True

    @contextmanager
    def locked(self) -> Iterator[bool]:
        """One process at a time changes the list and the routes it names.

        The init script runs `zippie down` while the agent still runs. Held only
        for the write, the lock would still let one side set a route while the
        other takes its address off the list, and that route stays for ever.
        With no lock to be had (a full or read-only disk, or two seconds of
        waiting) the caller goes on: a stop must not hang, and reaching home
        comes first. The write itself reports a fault of the disk. Yields whether
        the lock is held.
        """
        if self._holding:
            yield True
            return
        lock = None
        held = False
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            lock = open(self.path.with_name(f"{self.path.name}.lock"), "w")
            self._wait_for(lock)
            held = True
        except OSError as exc:
            log.warning("no lock on the pinned home routes: %s", exc)
        self._holding = True
        try:
            yield held
        finally:
            self._holding = False
            if lock is not None:
                lock.close()

    @staticmethod
    def _wait_for(lock: IO[str]) -> None:
        for _ in range(_LOCK_TRIES):
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return
            except BlockingIOError:
                time.sleep(_LOCK_PAUSE_S)
        raise TimeoutError("another process holds it")

    def add(self, ip: str, *, seed: Iterable[str] = ()) -> bool:
        with self.locked():
            current = self.load_or_none()
            routes = list(seed) if current is None else list(current)
            if ip not in routes:
                routes.append(ip)
            return self.save(routes)

    def remove(self, removed: Iterable[str], *, keep: Iterable[str] = ()) -> bool:
        drop = {r.strip() for r in removed}
        with self.locked():
            routes = [ip for ip in self.load() if ip not in drop]
            for ip in keep:
                if ip not in routes:
                    routes.append(ip)
            return self.save(routes)
