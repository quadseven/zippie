"""When to hold the upload back, and how far. No router call in here.

An upload fills the queue between the router and the hotspot, and then every other
packet waits behind it (2026-12-31: 21 Mbit/s up took that first hop from 6 to 388 ms).
cake (`shaper.py`) is always in the path and costs download speed (#767). This is
out of the path until the first hop's delay climbs while the bond uploads, starts
from what was really sent, and lets go when the hop is quick again.

`UploadHold.step` is called about five times a second. It returns the limit in kbit/s,
or `None` for no hold. Every doubt ends in `None`.
"""

from __future__ import annotations

import statistics
from collections import deque
from dataclasses import dataclass, field

READINGS = 5
CLIMB_MS = 40.0
CALM_MS = 15.0
# A ping still open after this long counts as slow with its age: in a jam the
# answers come seconds late, so waiting for them would miss the start.
OPEN_MS = 200.0
CLIMB_PASSES = 3
SILENCE_S = 5.0
MIN_UPLOAD_KBIT = 2000.0
LEG_SHARE = 0.9
CUT = 0.7
CUT_EVERY_S = 0.6
RAISE = 1.1
RAISE_EVERY_S = 1.0
# Between calm and slow the limit goes up too, or the hold would stand there for ever.
RAISE_SLOWLY_EVERY_S = 5.0
FLOOR_KBIT = 2000.0
# The answers to a download need about 6 percent of it (#763).
ANSWER_ROOM = 0.1
CALM_FOR_S = 10.0
# Below this share of the limit the upload does not need the hold any more.
IDLE_SHARE = 0.5
OPEN_FACTOR = 2.0
USELESS_S = 20.0
# The clock above starts again when the floor moves, and between calm and slow it
# does not run at all. This one runs from the last calm reading, whatever happens.
NO_CALM_S = 60.0
USELESS_REST_S = 60.0
REST_MEMORY_S = 1800.0
REST_BUCKET_S = 60.0


@dataclass(frozen=True)
class Ping:
    """One ping to the hotspot: when it left, and its answer in ms, if any."""

    sent_at: float
    answer_ms: float | None


@dataclass(frozen=True)
class Reading:
    now: float
    #: Names the hotspot behind the leg, not the leg: the rest belongs to it.
    hotspot: str | None
    pings: tuple[Ping, ...]
    upload_kbit: float
    download_kbit: float
    #: The share of the bond's upload that this leg carries.
    leg_share: float
    #: A root queue on the bond that is not ours.
    foreign_queue: bool = False


@dataclass
class _Rest:
    """The lowest delay seen in the last half hour, in buckets of a minute."""

    buckets: deque[tuple[float, float]] = field(default_factory=deque)

    def learn(self, now: float, ms: float) -> None:
        if self.buckets and now - self.buckets[-1][0] < REST_BUCKET_S:
            started, low = self.buckets[-1]
            self.buckets[-1] = (started, min(low, ms))
        else:
            self.buckets.append((now, ms))
        while now - self.buckets[0][0] > REST_MEMORY_S:
            self.buckets.popleft()

    @property
    def ms(self) -> float | None:
        return min((low for _, low in self.buckets), default=None)


def delay_now(pings: tuple[Ping, ...], now: float) -> float | None:
    """The median of the last readings, or `None` when there is no reading."""
    # The last answer to ARRIVE may belong to an old ping, so look at all of them.
    arrivals = [p.sent_at + p.answer_ms / 1000.0 for p in pings if p.answer_ms is not None]
    if not arrivals or now - max(arrivals) > SILENCE_S:
        return None
    values: list[float] = []
    for ping in reversed(pings):
        age_ms = (now - ping.sent_at) * 1000.0
        if ping.answer_ms is not None:
            values.append(ping.answer_ms)
        elif age_ms >= OPEN_MS:
            values.append(age_ms)
        if len(values) == READINGS:
            break
    if len(values) < READINGS:
        return None
    return statistics.median(values)


@dataclass
class UploadHold:
    limit_kbit: float | None = None
    why: str = ""
    delay_ms: float | None = None
    rest_ms: float | None = None
    _hotspot: str | None = None
    _rest: _Rest = field(default_factory=_Rest)
    _learned: float = float("-inf")
    _climbing: int = 0
    _first_kbit: float = 0.0
    _changed_at: float = 0.0
    _calm_since: float | None = None
    _last_calm: float = 0.0
    _at_floor_since: float | None = None
    _no_hold_before: float = float("-inf")

    def lost(self) -> None:
        """tc shows no queue of ours, so there is none, whatever we asked for."""
        self._let_go("the queue is gone")

    def step(self, r: Reading) -> float | None:
        if r.hotspot != self._hotspot:
            self._hotspot, self._rest = r.hotspot, _Rest()
            self._learned = float("-inf")
            self._let_go("another hotspot")
        self.delay_ms = delay_now(r.pings, r.now)
        for ping in r.pings:
            if ping.answer_ms is not None and ping.sent_at > self._learned:
                self._rest.learn(r.now, ping.answer_ms)
                self._learned = ping.sent_at
        self.rest_ms = self._rest.ms

        if r.hotspot is None or r.foreign_queue:
            return self._let_go("no leg to watch" if r.hotspot is None else "another queue")
        if self.delay_ms is None or self.rest_ms is None:
            return self._let_go("no reading")
        if r.leg_share < LEG_SHARE:
            return self._let_go("other legs carry too")

        above = self.delay_ms - self.rest_ms
        self._climbing = self._climbing + 1 if above > CLIMB_MS else 0
        floor = max(FLOOR_KBIT, r.download_kbit * ANSWER_ROOM)
        if self.limit_kbit is None:
            return self._maybe_start(r, floor)
        return self._hold(r, above, floor)

    def _maybe_start(self, r: Reading, floor: float) -> float | None:
        if (
            self._climbing >= CLIMB_PASSES
            and r.upload_kbit >= MIN_UPLOAD_KBIT
            and r.now >= self._no_hold_before
        ):
            self._first_kbit = r.upload_kbit
            self._last_calm = r.now
            self.why = "the first hop is slow under upload"
            self._set(r, r.upload_kbit * CUT, floor)
        return self.limit_kbit

    def _hold(self, r: Reading, above: float, floor: float) -> float | None:
        assert self.limit_kbit is not None
        waited = r.now - self._changed_at
        if above < CALM_MS:
            self._last_calm = r.now
        elif r.now - self._last_calm >= NO_CALM_S:
            return self._useless(r)
        if above > CLIMB_MS:
            self._calm_since = None
            if self._at_floor_since is not None and r.now - self._at_floor_since >= USELESS_S:
                return self._useless(r)
            if self._climbing >= CLIMB_PASSES and waited >= CUT_EVERY_S:
                self._set(r, self.limit_kbit * CUT, floor)
            return self.limit_kbit
        if above >= CALM_MS:
            self._calm_since = None
            return self._open_a_little(r, floor, waited, RAISE_SLOWLY_EVERY_S)
        if self._calm_since is None:
            self._calm_since = r.now
        idle = r.upload_kbit < self.limit_kbit * IDLE_SHARE
        if r.now - self._calm_since >= CALM_FOR_S and idle:
            return self._let_go("calm")
        return self._open_a_little(r, floor, waited, RAISE_EVERY_S)

    def _open_a_little(
        self, r: Reading, floor: float, waited: float, every_s: float
    ) -> float | None:
        assert self.limit_kbit is not None
        if waited >= every_s:
            self._set(r, self.limit_kbit * RAISE, floor)
            if self.limit_kbit >= self._first_kbit * OPEN_FACTOR:
                return self._let_go("open again")
        return self.limit_kbit

    def _useless(self, r: Reading) -> None:
        self._no_hold_before = r.now + USELESS_REST_S
        return self._let_go("it did not help")

    def _set(self, r: Reading, kbit: float, floor: float) -> None:
        self.limit_kbit = max(kbit, floor)
        self._changed_at = r.now
        if self.limit_kbit > floor:
            self._at_floor_since = None
        elif self._at_floor_since is None:
            self._at_floor_since = r.now

    def _let_go(self, why: str) -> None:
        if self.limit_kbit is not None:
            self.why = why
        self.limit_kbit = None
        self._climbing = 0
        self._calm_since = self._at_floor_since = None
