"""Adaptive cake rate for the bond (#41).

cake on `pbz0` (`agent.py`'s `_ensure_bond_shaped`, #42) only controls a queue
while its configured rate sits BELOW what the carrying legs can actually move.
#42 shipped that shaper with a rate an operator has to guess and re-tune by
hand - right for whichever house wifi or motorway it was measured on, wrong
everywhere the bond's own leg mix is different, and silently wrong in both
directions: too high and cake never queues and bufferbloat returns while
looking fine; too low and the bond is capped while legs sit idle. This module
estimates the rate instead, from the same per-leg counters the policy already
publishes (`rx_bps`, `tx_bps`), and hands `agent.py` a new target only when it
is worth re-applying.

WHY NOT THE LIVE THROUGHPUT DIRECTLY. `rx_bps`/`tx_bps` are this pass's actual
byte-counter delta (`counters.py`) - real traffic, not capacity. An idle leg
reads near zero between transfers, and shaping to that would throttle the very
next burst on a link that was never actually limited - "no traffic right now"
is not "no capacity". So each leg's capacity is tracked as an OBSERVED PEAK
that RISES AT ONCE (more throughput than expected is direct proof the link can
carry it - there is nothing to smooth) and FALLS ONLY WHILE THE LEG SHOWS A
QUEUE. A finished download does not mean the link got slower.

WHY THE ROUND TRIP IS NEEDED (#756). The bond carries no more than the shaper
lets through, so throughput alone can never show that a link is faster than the
present rate: the rate stayed where it started. So while the shaper is the
limit and the leg's round trip is flat, the estimate goes up in steps. When a
queue then shows on the leg, what the leg carries at that moment IS its
capacity, and the estimate goes there. The probes that measure the round trip
do not pass through the shaper, so its own queue does not show in them.

After a restart no leg has shown a queue yet, and steps of a quarter from the
floor held a download at a tenth of the link for 18 seconds (#767). So until the
first queue the steps are large and come on every pass. They go past the link on
purpose. The first queue on any leg ends the start for all legs, and what lies
above the most a leg really carried was a guess and goes. Slow answers from a leg
that carries nothing are no queue, and an upload does not end the download's start.

A queue on a leg that carries much less than the shaper allows means the link
got slower (or another user fills it). That is weaker proof, so the estimate
then falls with the time constant `decay_s`. Thirty seconds is reasoned, not
measured: from 50 to 6 Mbit/s takes about a minute, and one bad moment of a few
seconds costs little.

Without a round trip nothing is known about a queue: the estimate neither
steps up nor falls.
"""

from __future__ import annotations

import math
import time
from collections import deque
from dataclasses import dataclass, field

# A queue stands on a leg when its round trip is this far above its lowest.
# The satellite leg read 28 ms at rest and 55 ms full (2026-12-26).
QUEUE_RATIO = 1.5
QUEUE_MIN_MS = 15.0
# One slow probe is noise: this many readings in a row must agree.
QUEUE_READINGS = 3
# The lowest round trip creeps up by this share a second, so that a leg which
# moved to a longer way is not taken for a full one for ever.
BASE_RISE_PER_S = 0.005
# The shaper is the limit when the traffic fills this share of its rate.
LIMITED_SHARE = 0.9
# A step must be larger than the 20 percent band, or it is never applied. The
# wait lets a queue show before the next one, and after a queue the leg rests.
RAISE_FACTOR = 1.25
RAISE_EVERY_S = 3.0
RAISE_REST_S = 60.0
# The step until the first queue shows. From the floor of 1 Mbit/s two of
# them pass 50 Mbit/s, so a download waits 3 seconds at most.
START_FACTOR = 8.0
# Only a leg that carries this much can end the start with a queue. It is what
# fills the smallest rate, 500 kbit/s up, so no leg makes a guess below it. More
# would be wrong: after a step past the link a slow leg fills little of the rate.
LOADED_BPS = LIMITED_SHARE * 500_000.0
# Less than this share of the other way is taken for its answers.
ANSWER_SHARE = 0.25
# The upload is never shaped below this share of the download, because the answers
# to the download must pass (#763). One 80 byte answer, with its list of gaps, for
# each full packet is 6 percent. An upload link slower than this share is therefore
# not shaped, which is what it has without a shaper.
ANSWER_ROOM = 0.1
# While a queue stands, a smaller change downwards is worth applying: inside the
# full band the rate could stay above the link.
QUEUE_BAND_SHARE = 0.25


def _changed_enough(previous: float, candidate: float, hysteresis_pct: float) -> bool:
    """Is `candidate` far enough from `previous` to be worth re-applying?

    A shaper whose rate moves on every tick's throughput noise is its own
    source of latency (#41's own words) - the same reason `weight_quantum`
    rounds path weights instead of installing every EWMA wobble as a new
    route. `previous <= 0` (nothing applied yet, or a floor of zero) treats
    any positive candidate as a real change - there is no ratio to take
    against zero.
    """
    if previous <= 0.0:
        return candidate > 0.0
    return abs(candidate - previous) / previous * 100.0 >= hysteresis_pct


@dataclass
class LegCapacityEstimator:
    """One leg's own peak-hold-with-decay estimate, in bits/sec, per direction.

    `download_bps` tracks this leg's `rx_bps` (home -> travel -> LAN clients);
    `upload_bps` tracks its `tx_bps` (travel -> home). Both start at 0 - a leg
    that has never been observed has proven no capacity yet, the same "no
    evidence yet" stance `has_ever_answered` and `rtt_ewma_ms is None` already
    take elsewhere in this bond.
    """

    decay_s: float = 30.0
    download_bps: float = 0.0
    upload_bps: float = 0.0
    _last_update: float | None = field(default=None, repr=False)
    _base_ms: float | None = field(default=None, repr=False)
    _base_at: float = field(default=0.0, repr=False)
    _recent_ms: deque[float] = field(
        default_factory=lambda: deque(maxlen=QUEUE_READINGS), repr=False
    )
    _raise_after: float = field(default=0.0, repr=False)
    # Down and up: whether the fast start is over, and the most really carried.
    _start_ended: tuple[bool, bool] = field(default=(False, False), repr=False)
    _carried: tuple[float, float] = field(default=(0.0, 0.0), repr=False)

    def queue_stands(self, rtt_ms: float | None, now: float) -> bool | None:
        """Does the round trip show a queue? `None` when it is not known."""
        if rtt_ms is None or rtt_ms <= 0.0:
            self._recent_ms.clear()
            return None
        if self._base_ms is None:
            self._base_ms = rtt_ms
        else:
            elapsed = max(0.0, now - self._base_at)
            self._base_ms = min(rtt_ms, self._base_ms * (1.0 + BASE_RISE_PER_S * elapsed))
        self._base_at = now
        self._recent_ms.append(rtt_ms)
        limit = max(self._base_ms * QUEUE_RATIO, self._base_ms + QUEUE_MIN_MS)
        if rtt_ms <= limit:
            return False
        if len(self._recent_ms) == QUEUE_READINGS and min(self._recent_ms) > limit:
            return True
        return None  # high, but not for long enough to say

    def learn(
        self,
        rx_bps: float | None,
        tx_bps: float | None,
        rtt_ms: float | None,
        now: float,
        limited: tuple[bool, bool] = (False, False),
    ) -> bool:
        """Take one pass's figures; `limited` says where the shaper is the limit.

        Returns whether a queue stands on the leg.
        """
        queued = self.queue_stands(rtt_ms, now)
        self.observe(rx_bps, tx_bps, now, queued=bool(queued), limited=limited)
        if queued:
            self._raise_after = now + RAISE_REST_S
        elif queued is False:
            self._raise(limited, now)
        return bool(queued)

    def _raise(self, limited: tuple[bool, bool], now: float) -> None:
        """One step up, on each way where the shaper is the limit."""
        resting = now < self._raise_after

        def factor(way: int) -> float:
            if not limited[way]:
                return 1.0
            if not self._start_ended[way]:
                return START_FACTOR
            return 1.0 if resting else RAISE_FACTOR

        down, up = factor(0), factor(1)
        self.download_bps *= down
        self.upload_bps *= up
        if RAISE_FACTOR in (down, up):
            self._raise_after = now + RAISE_EVERY_S

    def filled(self, rx_bps: float | None, tx_bps: float | None) -> tuple[bool, bool]:
        """Which ways can have caused a queue on this leg: a leg that carries next
        to nothing answers slowly for another reason."""
        rx, tx = rx_bps or 0.0, tx_bps or 0.0
        loaded = max(rx, tx) >= LOADED_BPS
        return loaded and rx >= tx * ANSWER_SHARE, loaded and tx >= rx * ANSWER_SHARE

    def end_start(self, ways: tuple[bool, bool]) -> None:
        """The first queue is there: small steps from now on, and what lies above
        the most that was really carried was a guess and goes."""
        if ways[0] and not self._start_ended[0]:
            self.download_bps = min(self.download_bps, self._carried[0])
        if ways[1] and not self._start_ended[1]:
            self.upload_bps = min(self.upload_bps, self._carried[1])
        self._start_ended = (self._start_ended[0] or ways[0], self._start_ended[1] or ways[1])

    def observe(
        self,
        rx_bps: float | None,
        tx_bps: float | None,
        now: float | None = None,
        queued: bool = False,
        limited: tuple[bool, bool] = (False, False),
    ) -> None:
        now = time.monotonic() if now is None else now
        elapsed = 0.0 if self._last_update is None else max(0.0, now - self._last_update)
        self._last_update = now
        # The round trip covers both ways. The answers to a download are a small
        # stream the other way, and they did not fill anything.
        rx, tx = rx_bps or 0.0, tx_bps or 0.0
        self._carried = (max(self._carried[0], rx), max(self._carried[1], tx))
        down_queued = queued and rx >= tx * ANSWER_SHARE
        up_queued = queued and tx >= rx * ANSWER_SHARE
        self.download_bps = self._track(self.download_bps, rx_bps, elapsed, down_queued, limited[0])
        self.upload_bps = self._track(self.upload_bps, tx_bps, elapsed, up_queued, limited[1])

    def _track(
        self,
        estimate: float,
        observed: float | None,
        elapsed: float,
        queued: bool,
        limited: bool,
    ) -> float:
        observed_val = 0.0 if observed is None else max(0.0, observed)
        if observed_val >= estimate:
            return observed_val  # a rise is proof; take it immediately
        if not queued:
            return estimate  # no traffic, or no queue: nothing says it got slower
        if limited or self.decay_s <= 0.0:
            return observed_val  # full and queueing: this is the capacity
        # elapsed == 0.0 (a None reading on the same tick, or two calls
        # sharing a timestamp) yields exp(0) = 1 - no decay over no time,
        # exactly as it should without a separate branch for it.
        decayed = estimate * math.exp(-elapsed / self.decay_s)
        return decayed if decayed > observed_val else observed_val


@dataclass
class ShaperRateController:
    """Turns per-leg throughput into a bond-wide cake rate, debounced.

    `update()` is meant to be called once a control-loop pass, with exactly
    the legs currently CONTRIBUTING (in the bond, real weight - #26's
    `activity == "carrying"`, not merely a member). It returns a new
    `(download_kbit, upload_kbit)` to apply, or `None` when nothing changed
    enough to be worth it - the caller does no work distinguishing those
    cases itself.
    """

    capacity_fraction: float = 0.85
    min_download_kbit: float = 1000.0
    min_upload_kbit: float = 500.0
    hysteresis_pct: float = 20.0
    decay_s: float = 30.0
    _legs: dict[str, LegCapacityEstimator] = field(default_factory=dict)
    _last_applied: tuple[float, float] | None = field(default=None, repr=False)
    _member_names: frozenset[str] = field(default_factory=frozenset)

    def __post_init__(self) -> None:
        # A fraction outside (0, 1] is meaningless (>1 asks the shaper to do
        # nothing; <=0 has no "less aggressive" reading the way the rest of
        # this file's zero-or-negative knobs do) so it clamps to the
        # reasoned default rather than producing a silently wrong rate -
        # this module has no "off" switch of its own; that is
        # `PolicyConfig.shaper_auto_rate`, checked by the caller before this
        # is ever constructed.
        if not (0.0 < self.capacity_fraction <= 1.0):
            self.capacity_fraction = 0.85

    def update(
        self,
        carrying: dict[str, tuple[float | None, float | None]],
        now: float | None = None,
        rtts: dict[str, float | None] | None = None,
    ) -> tuple[float, float] | None:
        now = time.monotonic() if now is None else now
        names = frozenset(carrying)
        membership_changed = names != self._member_names
        self._member_names = names

        limited = (False, False)
        if self._last_applied is not None:
            down, up = self._last_applied
            limited = (
                sum(rx or 0.0 for rx, _ in carrying.values()) >= LIMITED_SHARE * down * 1000.0,
                sum(tx or 0.0 for _, tx in carrying.values()) >= LIMITED_SHARE * up * 1000.0,
            )

        queued = False
        ended = (False, False)
        for name, (rx_bps, tx_bps) in carrying.items():
            est = self._legs.setdefault(name, LegCapacityEstimator(decay_s=self.decay_s))
            if est.learn(rx_bps, tx_bps, (rtts or {}).get(name), now, limited):
                queued = True
                down, up = est.filled(rx_bps, tx_bps)
                ended = (ended[0] or down, ended[1] or up)
        # On all legs, also one that is away: the one rate is the sum of them.
        for est in self._legs.values():
            est.end_start(ended)
        total_down_bps = sum(self._legs[name].download_bps for name in carrying)
        total_up_bps = sum(self._legs[name].upload_bps for name in carrying)

        # kbit, matching sqm's own uci units (and cake's `bandwidth` param).
        target_down = max(self.min_download_kbit, total_down_bps * self.capacity_fraction / 1000.0)
        target_up = max(
            self.min_upload_kbit,
            total_up_bps * self.capacity_fraction / 1000.0,
            target_down * ANSWER_ROOM,
        )

        if self._last_applied is None or membership_changed:
            self._last_applied = (target_down, target_up)
            return self._last_applied

        prev_down, prev_up = self._last_applied
        down_band = up_band = self.hysteresis_pct
        if queued and target_down < prev_down:
            down_band *= QUEUE_BAND_SHARE
        if queued and target_up < prev_up:
            up_band *= QUEUE_BAND_SHARE
        if _changed_enough(prev_down, target_down, down_band) or _changed_enough(
            prev_up, target_up, up_band
        ):
            self._last_applied = (target_down, target_up)
            return self._last_applied
        return None

    def force_reapply(self) -> None:
        """Forget the last-applied rate, so the next `update()` returns a
        target regardless of the hysteresis band.

        For the caller to call after a `tc` apply it issued did NOT actually
        take (a failed change, or a read-back that disagrees) - the
        estimate's own idea of "already applied" would otherwise be wrong,
        and the next real change might not arrive until the estimate drifts
        again on its own. Membership-change re-applies already bypass the
        band the same way; this is the same escape hatch for a write that
        silently did not land.
        """
        self._last_applied = None
