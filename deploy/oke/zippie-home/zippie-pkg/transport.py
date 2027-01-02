"""The plumbing: UDP sockets per link, and the loop that moves packets.

Everything else in the bond is policy -- what SHOULD happen. This is the part
that actually moves bytes, and it is where the layers meet:

    WireGuard  --(local UDP)-->  Transport  --(one socket per link)-->  home
                                     |
                     Scheduler (which link, how many copies)
                     RetransmitBuffer (answer a NACK on a DIFFERENT link)
                     Reassembler (dedupe, reorder)  <-- receive side
                     NackTracker (ask for what went missing)

WHY WIREGUARD STAYS IN CHARGE OF CRYPTO
---------------------------------------
The agent points WireGuard's peer endpoint at a loopback port that this module
owns. WireGuard encrypts as usual and hands us finished UDP datagrams; we add a
13-byte header, spray or duplicate them across links, and the far end reverses
it and hands them to the real WireGuard server. Payloads are opaque to us
throughout -- there is no second crypto layer to get wrong, and a bug in this
file cannot leak plaintext.

PYTHON 3.9 ON THE ROUTER
------------------------
The GL-MT3000 ships 3.9.15, so: `from __future__ import annotations` for the
newer typing syntax, no `match`, and `selectors` rather than asyncio -- one
thread, one poll loop, no event-loop machinery on a 256 MB box.

FAILURE POSTURE
---------------
A single link failing is the NORMAL case, not an error. Every per-socket
operation is individually guarded: a send that fails marks that link and moves
on to the next, and the loop keeps running. The only thing that stops the loop
is being told to stop.
"""

from __future__ import annotations

import ctypes
import errno
import logging
import os
import selectors
import socket
import struct
import sys
import threading
import time
from collections import deque
from dataclasses import dataclass, replace

from zippie.auth import (
    AuthLevel,
    Identity,
    UnauthenticatedError,
    pack_auth,
    unpack_auth,
)
from zippie.classify import Classifier, ClassifierConfig
from zippie.datapath import (
    HEADER_LEN,
    DEFAULT_DUPLICATE_FANOUT,
    FLAG_DUPLICATE,
    FLAG_KEEPALIVE,
    FLAG_FIRST,
    FLAG_KEEPALIVE_REPLY,
    MAX_FORWARD_JUMP,
    DatapathError,
    Frame,
    LegReading,
    PathState,
    Reassembler,
    Scheduler,
    quickest_leg,
)
from zippie.retransmit import NackTracker, RetransmitBuffer, RetransmitConfig

log = logging.getLogger("zippie.transport")

# Control frames ride the same socket as data, distinguished by a flag rather
# than a separate port -- one fewer socket per link, and a NACK follows exactly
# the same path-selection logic as everything else.
#
# Bits 0x01 (duplicate), 0x02 (keepalive) and 0x08 (keepalive reply) are
# datapath.py's; these two are the transport's own. Listed together because the
# byte is shared and a collision would be a silent misread on the wire.
#
# The Go port reserves 0x10 for FEC parity and 0x20 for sealed client frames.
# tests/test_nack_waits_for_leg_progress checks both Go flag definitions.
FLAG_NACK = 0x04
# THIS FRAME IS AN ANSWER TO A NACK, not the original arriving late (#108).
#
# A resend travels on a different leg when possible. It can carry a sequence
# far ahead of that leg's own traffic. The receiver still delivers the data,
# but uses this hint to leave the leg's progress unchanged.
FLAG_RETRANSMIT = 0x40
# Recognize the legacy Python hint on receive during rolling upgrades.
_LEGACY_PYTHON_RETRANSMIT = 0x20

# Travel keepalive requests use zero bytes before an RTT is known, two
# for an RTT, and exactly this one byte for a leg outside the carrying set.
_PROBE_ONLY = b"\x00"

_RECV_MAX = 65535

# HOW LONG A STREAM MUST BE SILENT before a frame bearing a different epoch may
# replace it. Matches epochTakeoverIdle in the Go transport, and the two must
# stay equal: a Go end and a Python end are the two halves of the same bond and
# a shorter window at one end is the window an attacker uses.
#
# The cost of getting this wrong in each direction: too short and an attacker
# can reset a briefly-idle stream at will; too long and a genuine peer restart
# stalls for that long before its first data frame is believed. Five seconds
# sits under the WireGuard handshake retry, so a restart is never delayed by
# more than one retry that would have happened anyway.
EPOCH_TAKEOVER_IDLE_S = 5.0

# How many datagrams to take from ONE ready socket before moving on.
#
# The loop used to take exactly one, so every datagram cost its own poll
# syscall and its own `tick()` pass. That is a per-DATAGRAM overhead on a loop
# whose ceiling is packets per second, and it was measurable: the loopback
# harness reported select-calls-per-datagram of exactly 1.00 (#22).
#
# BOUNDED, not "drain until EAGAIN", for two reasons that both bite in the
# field. One leg receiving faster than the loop can drain it would otherwise
# starve every other leg and the local socket, so a busy download would stall
# the uplink. And `tick()` is what releases packets stuck behind a reorder gap
# and what sends NACKs when they come due - both are deadline-driven, and a
# loop that stops returning to them turns a bounded stall into an unbounded
# one. 32 is comfortably more than the burst a single wake-up usually holds,
# and at the ~1000 packets/s this datapath sustains on the router it is ~30 ms
# of work between ticks against a 250 ms reorder deadline.
RECV_BATCH = 32

# How many ordinary packets _fetch_local takes ahead of the loop. The most ever seen
# waiting at home was 350 kB, about 250 packets. Beyond this the rest stays in the
# socket, whose own size still bounds it.
WAITING_MAX = 1024

_IP_RECVTOS = 13  # linux/in.h; the socket module names it from Python 3.10 on

# The most missing sequences one received datagram may enumerate. Tied to the
# NACK tracker's own ceiling, because scanning further than it will accept is
# definitionally wasted work. See Transport._note_gaps.
MAX_GAP_SCAN = NackTracker.MAX_PENDING

# How long a gap waits while one leg carries (#757). It forgives the small
# reordering inside one leg. Go: QuickNackDelay.
QUICK_NACK_DELAY_MS = 2

# HOW LONG A GAP MAY BE HELD WAITING FOR A LEG TO PROVE IT MOVED PAST, as a
# fraction of the reorder deadline (#108).
#
# DERIVED, NOT A SECOND CONSTANT. The point of waiting is to be ANSWERED, and
# the answer has to arrive before the reassembler gives up on the gap - past
# that the retransmit is a frame bought for nothing, and one that shows up as
# `too_late_dropped` rather than as recovery. So the ceiling is a property of
# `reorder_deadline_ms`: shorten the deadline and the wait shortens with it,
# instead of silently paying for answers that can no longer be used.
#
# 0.6 leaves 40% of the deadline for the NACK to travel, be answered, and come
# back on a different leg. At the packet-mode default of 250 ms that is a
# 150 ms wait and 100 ms of budget for the round trip, against legs measured at
# 33/73/334 ms on the travel router. The floor is `nack_delay_ms` itself, so a deployment
# that shortens the reorder deadline below the NACK delay degrades to exactly
# the pre-#108 behaviour rather than to something worse than it.
NACK_MAX_DELAY_FRACTION = 0.6


# ---- adaptive recovery (#62) -----------------------------------------------
#
# The fixed 250 ms reorder deadline and 400 ms retransmit window are sized for
# the legs this bond ordinarily carries (33/73/334 ms measured on the travel
# router). Starlink can produce latency spikes and loss bursts well past
# those - the issue's own motivating case - and a deadline too short for the
# spike means packets expire before a NACK/retransmit cycle can complete:
# `too_late_dropped` climbs, and the application sees a stall it should not
# have had to.
#
# WHY ONE ADAPTIVE QUANTITY, NOT THREE. reorder_deadline_ms, retransmit
# hold_ms and the NACK ceiling are already a derivation, not three
# independent knobs - Transport.__init__ computes hold_ms's margin and
# max_delay_ms from reorder_deadline_ms once, at construction. Threading a
# live-mutable value through Reassembler, NackTracker and RetransmitBuffer
# independently would be a bigger surface for the identical problem this
# already solves once. So AdaptiveRecovery below owns exactly one number -
# the reorder deadline - and re-derives the other two from it on every
# change, the same way construction does.
#
# THE SIGNALS ARE WHAT TRANSPORT ALREADY PUBLISHES. `too_late_dropped` counts
# frames, resent ones too, that arrived after the deadline gave up: exactly "the
# deadline was too short". `gaps_abandoned` and `nacks.stats.capped` are NOT
# used, because they also climb when a frame is lost for good, and no deadline
# brings that one back. They once were: a leg that dropped half its packets
# drove the deadline to its ceiling, so each loss stalled the stream for a
# second, and requests went out after the far end's hold had ended. `_link_rtt` (the last answered keepalive per leg) adds the
# RTT/tail evidence the issue's "What" section also asks for, restricted to
# legs `_heard_recently` still trusts - a leg's last reading before it goes
# silent must not pin a stale, possibly-bad RTT in the decision forever.
#
# NOT `agent.py`'s PathRuntime.rtt_tail_ms. This module is shared,
# byte-identical code between the travel router and the home pod
# (test_manifest_copy_in_sync.py) - PathRuntime is router-only scheduling
# state that home's transport never builds, so depending on it here would
# make the two ends' adaptive behaviour asymmetric for no reason the issue
# asks for. `_link_rtt` is something both ends already track.
#
# HOW OFTEN THIS RE-EVALUATES. `tick()` runs on every pass of the transport
# loop - up to once per datagram under load - so evaluating on every call
# would make the deadline swing on individual packets instead of on sustained
# conditions. Gated to once per ADAPT_EVAL_INTERVAL_S, the same
# rate-limiting shape as every other periodic decision in this codebase.
ADAPT_EVAL_INTERVAL_S = 1.0

# How long the widest spread between the legs still counts after it was last
# seen. Home probes every HOME_PROBE_INTERVAL_S (2 s), so it spans two fresh
# readings. A spread is a measurement, so it ends when the readings stop showing
# it; only what late packets earned falls in the slow steps below. If both fell that
# way, one reading with 550 ms of spread would take 70 seconds to wear off.
ADAPT_SKEW_HOLD_S = 5.0

# How far one evaluation may move the deadline, in either direction. Bounded
# so a single bad second cannot jump straight to the ceiling - the point of
# stepping is that sustained impairment earns a wider window and a blip does
# not.
ADAPT_STEP_MS = 50

# How many CONSECUTIVE healthy evaluations are required before stepping the
# deadline back down. This is the acceptance criterion's hysteresis: recovery
# timing must return toward baseline only after SUSTAINED healthy evidence,
# not the instant one good second is seen after a bad one. At the 1 s
# evaluation interval this is a 5 s healthy run per step down - much shorter
# than the widening a real Starlink obstruction earns, so a bond that
# recovers stays widened only briefly, not for the rest of the trip.
ADAPT_SUSTAINED_HEALTHY_EVALS = 5

# A leg's RTT counts as impairment evidence once it exceeds this fraction of
# the CURRENT deadline. Below 1.0 deliberately: the point is to widen ahead of
# loss, not only after packets have already been abandoned. 0.8 leaves 20%
# headroom before the reassembler would actually give up on a gap from that
# leg alone.
ADAPT_RTT_HEADROOM = 0.8

# THE EXPLICIT UPPER BOUND the acceptance criteria require. Default is a
# multiple of whatever baseline the deployment configured, capped by a hard
# ceiling in milliseconds so a misconfigured baseline cannot compute an
# unbounded one. 4x the packet-mode default (250 ms) is 1000 ms, which is
# comfortably past the legs measured on the travel router while still being a
# small fraction of the standdown timers elsewhere in this codebase (1.5 s
# RTT / 20 s sustained) - wide enough to ride out a spike, nowhere near long
# enough to read as a stall on its own.
ADAPT_MAX_DEADLINE_MULTIPLIER = 4
ADAPT_MAX_DEADLINE_HARD_CEILING_MS = 1000


@dataclass
class AdaptiveRecoveryStats:
    increases: int = 0
    decreases: int = 0
    reorder_deadline_ms: int = 0

    def as_dict(self) -> dict[str, int]:
        return {
            "increases": self.increases,
            "decreases": self.decreases,
            "reorder_deadline_ms": self.reorder_deadline_ms,
        }


class AdaptiveRecovery:
    """Owns the ONE live-adaptive number (see the module comment above) and
    derives the retransmit hold and NACK ceiling from it on every change.

    Pure and clock-injectable: no socket, no thread, nothing about legs by
    name - it is handed cumulative counters and a worst-RTT reading, and
    returns whether anything changed. That is what makes it unit-testable
    without a real bond, the same seam RetransmitBuffer and NackTracker
    already use.
    """

    def __init__(
        self,
        baseline_deadline_ms: int,
        hold_margin_ms: int,
        nack_delay_ms: int,
        *,
        max_deadline_ms: int | None = None,
        step_ms: int = ADAPT_STEP_MS,
        eval_interval_s: float = ADAPT_EVAL_INTERVAL_S,
        sustained_healthy_evals: int = ADAPT_SUSTAINED_HEALTHY_EVALS,
        rtt_headroom: float = ADAPT_RTT_HEADROOM,
        _clock=time.monotonic,
    ) -> None:
        self.baseline_ms = baseline_deadline_ms
        self.deadline_ms = baseline_deadline_ms
        # Margin retransmit hold_ms keeps ABOVE the reorder deadline,
        # preserved from whatever the deployment originally configured
        # (RetransmitConfig's 400 default against the operational 250ms
        # reorder deadline is a 150 ms margin) rather than reset to a new
        # constant - see hold_ms() below.
        self._hold_margin_ms = hold_margin_ms
        self._nack_delay_ms = nack_delay_ms
        # `is not None`, NOT a truthy check: an explicit max_deadline_ms=0
        # is a real value, not "unset", and a truthy check would silently
        # replace it with the computed default - the exact bug this line
        # exists to not have. Rejected outright rather than clamped: a
        # ceiling at or below baseline would make widening silently never
        # happen (deadline_ms starts at baseline and `<` a same-or-lower
        # ceiling is never true), which is a misconfiguration that deserves
        # to fail loud here, at construction, same as every other invalid
        # combination this constructor already refuses.
        if max_deadline_ms is not None and max_deadline_ms <= baseline_deadline_ms:
            raise ValueError(
                f"max_deadline_ms ({max_deadline_ms}) must be greater than "
                f"baseline_deadline_ms ({baseline_deadline_ms}), or omitted "
                f"to compute a default"
            )
        self.max_deadline_ms = (
            max_deadline_ms
            if max_deadline_ms is not None
            else min(
                ADAPT_MAX_DEADLINE_MULTIPLIER * baseline_deadline_ms,
                ADAPT_MAX_DEADLINE_HARD_CEILING_MS,
            )
        )
        self._step_ms = step_ms
        self._eval_interval_s = eval_interval_s
        self._sustained_healthy_evals = sustained_healthy_evals
        self._rtt_headroom = rtt_headroom
        self._clock = _clock
        # deadline_ms is this floor plus what late packets and round trips earned.
        self._skew_floor_ms = baseline_deadline_ms
        self._skew_seen = 0.0
        self._next_floor_ms = 0  # the widest floor since _skew_seen
        self._last_eval: float | None = None
        self._last_late = 0
        self._healthy_streak = 0
        self.stats = AdaptiveRecoveryStats(reorder_deadline_ms=baseline_deadline_ms)

    def eval_due(self, now: float) -> bool:
        return self._last_eval is None or (now - self._last_eval) >= self._eval_interval_s

    def maybe_adapt(
        self,
        *,
        late_total: int,
        worst_rtt_ms: float | None,
        peer_skew_ms: float | None = None,
        now: float | None = None,
    ) -> bool:
        """Call as often as you like; internally rate-limited to
        `eval_interval_s`. Returns True if the deadline moved, which is the
        caller's signal to push the new derived values into the reassembler,
        retransmit buffer and nack tracker.

        `late_total` is a CUMULATIVE counter (from the stats Transport already
        owns); the delta is tracked here so the caller does not have to.
        """
        now = self._clock() if now is None else now
        skew_floor_ms = self.baseline_ms
        if peer_skew_ms is not None:
            # Leave the same 40% of the reorder window for a NACK round trip.
            # The extra 20 ms covers scheduling and probe rounding.
            needed = int((peer_skew_ms + 20) / NACK_MAX_DELAY_FRACTION + 0.999)
            skew_floor_ms = min(self.max_deadline_ms, max(self.baseline_ms, needed))
        if skew_floor_ms > self.deadline_ms:
            self.deadline_ms = self._skew_floor_ms = skew_floor_ms
            self._skew_seen = now
            self._next_floor_ms = 0
            self.stats.increases += 1
            self.stats.reorder_deadline_ms = skew_floor_ms
            self._healthy_streak = 0
            return True
        lapsed = self._track_skew(now, skew_floor_ms)
        if not self.eval_due(now):
            return lapsed
        first_eval = self._last_eval is None
        self._last_eval = now
        late_delta = late_total - self._last_late
        self._last_late = late_total
        if first_eval:
            # Nothing to compare the first delta against; wait for the next
            # window rather than reading process-start counters as a burst.
            return lapsed

        rtt_pressure = (
            worst_rtt_ms is not None and worst_rtt_ms > self.deadline_ms * self._rtt_headroom
        )
        impaired = late_delta > 0 or rtt_pressure

        changed = lapsed
        if impaired:
            self._healthy_streak = 0
            if self.deadline_ms < self.max_deadline_ms:
                self.deadline_ms = min(self.max_deadline_ms, self.deadline_ms + self._step_ms)
                self.stats.increases += 1
                changed = True
        elif self.deadline_ms > self._skew_floor_ms:
            self._healthy_streak += 1
            if self._healthy_streak >= self._sustained_healthy_evals:
                self.deadline_ms = max(self._skew_floor_ms, self.deadline_ms - self._step_ms)
                self.stats.decreases += 1
                self._healthy_streak = 0
                changed = True

        self.stats.reorder_deadline_ms = self.deadline_ms
        return changed

    def _track_skew(self, now: float, floor_ms: int) -> bool:
        """Follow a floor that is not above the deadline. True when an old,
        wider one lapsed and took the deadline down with it."""
        if floor_ms >= self._skew_floor_ms:
            self._skew_floor_ms, self._skew_seen, self._next_floor_ms = floor_ms, now, 0
            return False
        self._next_floor_ms = max(self._next_floor_ms, floor_ms)
        if now - self._skew_seen < ADAPT_SKEW_HOLD_S:
            return False
        self.deadline_ms -= self._skew_floor_ms - self._next_floor_ms
        self._skew_floor_ms, self._skew_seen = self._next_floor_ms, now
        self._next_floor_ms = 0
        self.stats.decreases += 1
        self.stats.reorder_deadline_ms = self.deadline_ms
        return True

    def hold_ms(self) -> int:
        return self.deadline_ms + self._hold_margin_ms

    def nack_max_delay_ms(self) -> int:
        return max(self._nack_delay_ms, int(self.deadline_ms * NACK_MAX_DELAY_FRACTION))


# How many unanswered probes one leg may have outstanding. Eight is ~4 s at the
# 500 ms default interval, far longer than any round trip worth measuring, and
# a leg silent for that long is being judged by link_rx_age_s rather than RTT.
_KA_OUTSTANDING_MAX = 8

# HOW MANY RECENT KEEPALIVE OUTCOMES ONE LEG'S link_loss_pct IS DRAWN FROM
# (#115). MEASURED, not guessed: a smaller window (20) was tried first and
# discarded because one keepalive per probe interval is a small sample, and
# small samples are noisy - 300 synthetic trials at a true 5% loss rate read
# anywhere from 0% to 20%, and at 30% loss anywhere from 0% to 55% (see
# tools/loopback_throughput.py's own module docstring pattern: measure before
# trusting a number). 40 roughly halves that spread (5% loss then reads
# 0-15%, 30% loss reads 10-47.5%) while staying unbiased - the MEAN across
# trials tracked the true rate at every window size tested, only the
# per-reading noise changed.
#
# 40 IS NOT A NEW TIME CONSTANT: policy.py's weight_rise_window_passes is
# already 40 for the identical reason ("40 passes is 20 s at the default
# 500 ms probe"), so this reuses an interval this codebase has already
# settled on rather than inventing a second one. At the shipped 500 ms probe
# interval that is a 20 s window: long enough to average out the noise above,
# short enough that a leg which stops dropping is believed again well inside
# the time a genuinely dead leg takes to be declared stale (PACKET_LINK_STALE_S
# in agent.py, 6 s) - this is a slower, coarser signal than that by design,
# since it is answering a different question. See link_loss_pct for what the
# number means and does not mean.
_KA_LOSS_WINDOW = 40

# HOW LONG A LEG MAY GO WITHOUT A SINGLE FRAME BEFORE stats_dict() STOPS
# COUNTING IT AS `healthy` (#4).
#
# The scheduler's own healthy flag only ever drops on a SEND error, and a
# peer that simply vanishes causes none: on 2026-09-04 the travel router went
# away at 10:18 ET and for the next 7 h the home end logged `healthy=1`
# every minute with `received` frozen at 29722112 and client_idle_s climbing
# past 27000. Nothing said "the peer is gone".
#
# WHY RECEIVE AGE AND NOT client_idle_s. client_idle_for_s stops advancing
# only when real client data stops, and a phone asleep on the router's wifi
# produces none. But the travel side probes every leg at the active cadence
# whether or not anyone is browsing (since #701 the probes do not back off
# while idle any more; only the WireGuard keepalive slows), so a leg the
# peer can still reach us on is heard from every couple of seconds, idle or
# not. Receive age therefore separates "the peer is gone" from "nobody is
# browsing"; idle time does not.
#
# 30 s IS FROM DATA, NOT A GUESS. Home stats for 2026-09-03/04, 1,896
# one-minute reports with the router present: the receive counter never once
# stood still for a minute except during one 18-minute absence, and it did
# not stand still for the 17 minutes that client_idle_s exceeded 30 s outside
# that absence either - there were none, because the router's phones chatter
# constantly. 30 s is fifteen missed probe opportunities on EVERY leg at the
# idle floor; a live peer on a bad link misses a few, never fifteen. It is
# deliberately slower than the travel side's own 6 s stale window, because
# this end has no failover to make and a false "gone" would page a human,
# and much faster than the 60 s stats line, so the first report after the
# peer vanishes already says so.
PEER_SILENT_S = 30.0
# Home tests the return direction independently. Three unanswered probes over
# six seconds stand a path down even if it still sends frames upstream.
HOME_PROBE_INTERVAL_S = 2.0
# How often the leg for small packets is judged again, so that a silent leg is noticed
# long before its next probe is due.
QUICKEST_JUDGE_S = 0.1
# A leg's longest pause is kept for one to two of these.
GAP_WINDOW_S = 2.0
HOME_STANDDOWN_S = 6.0
HOME_LINK_PRUNE_S = PEER_SILENT_S * 2
# The router's quick takeover (takeover.go). A probe with this payload says that the
# leg rests. A leg that comes into use while others have been silent for this long
# replaces them, until they are heard again.
_REST = struct.Struct("!BQ")  # zero, then the number of the router's next packet
REPLACED_SILENT_S = 0.4
# The way down can die just before the way up, so home looks again for this long.
REPLACE_FOR_S = 1.0

# WireGuard's public wire format leaves its message type and total length
# visible. That is enough to separate its own handshakes and empty transport
# keepalives from encrypted client data without inspecting any plaintext.
_WG_CONTROL_LENGTHS = {1: 148, 2: 92, 3: 64}
_WG_TRANSPORT_DATA = 4
_WG_TRANSPORT_OVERHEAD = 32
_IPV4_UDP_HEADER_BYTES = 28

# WHAT link_bytes() COUNTS, as a versioned name. Bumped whenever the counting
# changes; the usage store records it in usage.json and the console reports
# it, so a reader can tell which definition a month was accumulated under
# (#183). v1, before legacy no. 261: payload bytes as handed to the socket.
# v2, current: v1 plus the IPv4 (20) and UDP (8) headers the carrier meters
# on every datagram, in both directions.
LINK_BYTES_DEFINITION = "v2-includes-ipv4-udp"


def _wireguard_client_bytes_estimate(datagram: bytes) -> int | None:
    """Estimated client bytes in a WireGuard datagram; None for overhead.

    Unknown shapes are treated as client traffic. The loopback socket is fed
    by WireGuard in production, but failing open here means a future protocol
    extension wakes a sleeping bond instead of being suppressed as overhead.
    For transport data the estimate removes WireGuard's visible 32-byte wire
    overhead; encrypted padding means the exact inner byte count is unknowable.
    """
    if len(datagram) < 4:
        return len(datagram)
    message_type = int.from_bytes(datagram[:4], "little")
    if _WG_CONTROL_LENGTHS.get(message_type) == len(datagram):
        return None
    if message_type == _WG_TRANSPORT_DATA:
        if len(datagram) == _WG_TRANSPORT_OVERHEAD:
            return None
        if len(datagram) > _WG_TRANSPORT_OVERHEAD:
            return len(datagram) - _WG_TRANSPORT_OVERHEAD
    return len(datagram)


class TransportError(RuntimeError):
    pass


class _TokenBucket:
    """A deliberate throughput ceiling for one link.

    NOT A SHAPER: there is no queue and no delay. A frame that does not fit is
    refused and the scheduler sends it elsewhere. Queueing would add latency to
    a bond whose whole purpose is avoiding it, and a queue on a deliberately
    tiny link never drains.

    The burst allowance is one second's worth, which matters because frames
    arrive in bursts from a scheduler that knows nothing about this cap. With
    no burst, a bucket refuses the second frame of every pair and turns a
    stated cap into something much smaller and far less predictable.
    """

    __slots__ = ("_capacity", "_tokens", "_per_sec", "_last", "_clock")

    def __init__(self, kbps: int, clock=time.monotonic) -> None:
        # kbit/s in, BYTES everywhere after. Plans are sold in kilobits and
        # frames are measured in bytes; getting this backwards is an 8x error
        # that still looks like a working limiter.
        per_sec = kbps * 1000 / 8
        self._capacity = per_sec
        self._tokens = per_sec
        self._per_sec = per_sec
        self._clock = clock
        self._last = clock()

    def allow(self, n: int) -> bool:
        now = self._clock()
        elapsed = now - self._last
        if elapsed > 0:
            # Clamped to the bucket size: an hour idle must not bank an hour of
            # budget and then release it at once, which is exactly the burst a
            # metered plan cannot absorb.
            self._tokens = min(self._capacity, self._tokens + elapsed * self._per_sec)
            self._last = now
        # A frame larger than the whole bucket would otherwise never pass and
        # the link would be dead rather than slow.
        need = min(float(n), self._capacity)
        if self._tokens < need:
            return False
        self._tokens -= need
        return True


@dataclass
class LinkEndpoint:
    """One physical link: where it sends, and what it binds to."""

    path_id: int
    name: str
    device: str | None  # SO_BINDTODEVICE target, e.g. "apclix0"
    remote: tuple[str, int]  # home endpoint for this link
    weight: int = 100
    # A DELIBERATE ceiling in kilobits per second; 0 means uncapped.
    #
    # NOT the same as a low weight. Weight decides this link's SHARE of
    # traffic, so a small weight on a busy bond still moves real volume, and on
    # a 5 GB plan a small share of a lot is the whole month. This is absolute,
    # and enforced at the last point before bytes leave.
    max_kbps: int = 0
    # Fixed local bind, home side only. The travel side dials out on ephemeral
    # source ports, so its links leave this None. The home side must LISTEN on
    # a known port (51901) for the sprayed frames to land, since the travel
    # router cannot know an ephemeral home port. None = ephemeral (dial-out).
    listen: tuple[str, int] | None = None


class _FirstLane:
    """Bounds what may go first, in step with first.go.

    A device that sends more than the rate is treated like any other until it is
    clearly under the rate again. Letting part of one stream go first would only put
    that stream out of order.
    """

    __slots__ = ("_per_s", "_burst", "_level", "_open", "_last", "_clock")

    def __init__(self, kbps: int, clock=time.monotonic) -> None:
        self._per_s = kbps * 1000 / 8
        self._burst = self._level = self._per_s / 2
        self._open = True
        self._clock = clock
        self._last = clock()

    def admit(self, n: int) -> bool:
        now = self._clock()
        self._level = min(self._burst, self._level + (now - self._last) * self._per_s)
        self._last = now
        # Below zero too, so that the rate counts while the lane is shut.
        self._level = max(-self._burst, self._level - n)
        if self._level < 0:
            self._open = False
        elif self._level >= self._burst / 2:
            self._open = True
        return self._open


@dataclass
class TransportStats:
    sent: int = 0
    received: int = 0
    send_errors: int = 0
    # Frames a deliberate per-link cap turned away. Counted apart from
    # send_errors: a capped link refusing traffic is working as configured,
    # and looks identical to one nobody scheduled onto unless it is named.
    rate_limited: int = 0
    malformed: int = 0
    nacks_received: int = 0
    no_path: int = 0
    client_payload_tx_bytes: int = 0
    client_payload_rx_bytes: int = 0
    # Frames whose epoch did not match a live stream: spoofed, stale, or a
    # restart that arrived while the current stream was still talking. Counted
    # apart from `malformed` because a well-formed frame from the wrong stream
    # is a different event from garbage, and on a public UDP port the first is
    # the one worth watching.
    unauthenticated: int = 0
    # The three header-MAC counters (auth.py). They are what a rollout is
    # WATCHED with, and they only ever move above the off rung:
    #
    #   mac_verified - arrived as v3 and the MAC checked out.
    #   mac_legacy   - arrived as v2 and was accepted because the rung still
    #                  tolerates legacy. This going to zero at both ends is the
    #                  signal that `require` is safe.
    #   mac_rejected - dropped for failing to authenticate. Counted apart from
    #                  `malformed` so a forgery, a key mismatch and a truncated
    #                  datagram can be told apart from outside the process.
    mac_verified: int = 0
    mac_legacy: int = 0
    mac_rejected: int = 0
    # Packets lost inside this machine, which every counter above reads as loss
    # on the link (#750). `send_buffer_full` is also in `send_errors`.
    send_buffer_full: int = 0
    local_send_errors: int = 0
    # Packets of the named devices that went first (_fetch_local).
    sent_first: int = 0

    def as_dict(self) -> dict[str, int]:
        return {
            "sent": self.sent,
            "received": self.received,
            "send_errors": self.send_errors,
            "malformed": self.malformed,
            "nacks_received": self.nacks_received,
            "no_path": self.no_path,
            # Counted at the send path but never reported until now, so a leg
            # deliberately throttled to a trickle looked exactly like a leg
            # whose radio was dying. That is the distinction max_kbps exists to
            # make, and it was invisible from outside the process.
            "rate_limited": self.rate_limited,
            "client_payload_tx_bytes": self.client_payload_tx_bytes,
            "client_payload_rx_bytes": self.client_payload_rx_bytes,
            # Reported unconditionally, unlike the three MAC counters: the
            # epoch gate runs at EVERY rung, so this one is never not the
            # answer to "is something spraying this port".
            "unauthenticated": self.unauthenticated,
            "send_buffer_full": self.send_buffer_full,
            "local_send_errors": self.local_send_errors,
            "sent_first": self.sent_first,
        }


# How much each of the bond's sockets may hold (#750). The kernel's own default,
# 212992 bytes, is about 90 full frames, which a satellite link fills in 20 ms.
# DECISIONS.md D41 says how these were chosen. The Go engine has the same two
# numbers in travel/datapath-go/zippie/sockbuf.go.
RECEIVE_BUFFER_BYTES = 2 << 20
SEND_BUFFER_BYTES = 512 << 10

# Linux only, from asm-generic/socket.h; the socket module does not name them.
_SO_SNDBUFFORCE = 32
_SO_RCVBUFFORCE = 33


def size_socket_buffers(sock: socket.socket, name: str) -> None:
    """Ask for the buffers above, and log what the kernel really gave.

    The forced option passes the kernel's limit and needs CAP_NET_ADMIN, which
    the agent and the home end have. Without it the plain option gives as much
    as the limit allows.
    """
    got = []
    short = False
    for forced, plain, asked in (
        (_SO_RCVBUFFORCE, socket.SO_RCVBUF, RECEIVE_BUFFER_BYTES),
        (_SO_SNDBUFFORCE, socket.SO_SNDBUF, SEND_BUFFER_BYTES),
    ):
        try:
            sock.setsockopt(socket.SOL_SOCKET, forced, asked)
        except PermissionError:
            sock.setsockopt(socket.SOL_SOCKET, plain, asked)
        size = sock.getsockopt(socket.SOL_SOCKET, plain)
        got.append(size)
        # The kernel doubles what it is given, to pay for its own bookkeeping.
        short = short or size < 2 * asked
    log.log(
        logging.WARNING if short else logging.INFO,
        "socket buffers on %s: receive %d, send %d bytes%s",
        name,
        *got,
        ", smaller than asked: raise net.core.rmem_max and wmem_max" if short else "",
    )


# Linux only, from asm-generic/socket.h and linux/sock_diag.h: nine counters of
# four bytes, of which the last is the datagrams dropped for a full buffer.
_SO_MEMINFO = 55
_MEMINFO = struct.Struct("9I")


def receive_drops(sock: socket.socket) -> int:
    """How many datagrams the kernel dropped because this socket was full."""
    return _meminfo(sock)[-1]


def bytes_waiting(sock: socket.socket) -> int:
    """What the unread datagrams take in the kernel, its bookkeeping included."""
    return _meminfo(sock)[0]


def _meminfo(sock: socket.socket) -> tuple[int, ...]:
    if sys.platform != "linux" or not isinstance(sock, socket.socket):
        return (0,) * 9  # Only Linux keeps the counts, and a test's stand-in has none.
    try:
        raw = sock.getsockopt(socket.SOL_SOCKET, _SO_MEMINFO, _MEMINFO.size)
    except OSError as exc:
        if exc.errno != errno.EBADF:
            raise
        return (0,) * 9  # The packet thread closed it while the agent was asking.
    return _MEMINFO.unpack(raw)


def make_udp_socket(
    device: str | None, bind: tuple[str, int] | None = None, *, join: str | None = None
):
    """A non-blocking UDP socket, optionally pinned to one interface.

    With `join`, "even" or "odd", it opens a port another process already holds, and
    takes the frames of that colour from it (join_port).

    SO_BINDTODEVICE is what makes a bond a bond: without it the kernel picks a
    source interface by its own routing table, and every "path" would leave via
    whichever link currently wins the default route -- N sockets, one actual
    path. Verified present on the target router before relying on it.
    """
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.setblocking(False)
    if device:
        if not hasattr(socket, "SO_BINDTODEVICE"):
            raise TransportError("SO_BINDTODEVICE unavailable; cannot pin a link")
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_BINDTODEVICE, device.encode() + b"\0")
    if sys.platform == "linux":
        size_socket_buffers(sock, device or "any interface")
    if join:
        if not bind:
            raise TransportError("a port to join is needed")
        join_port(sock, bind, join)
        return sock
    if bind:
        sock.bind(bind)
        # A leg without a fixed port has none before its first send. Only this engine's
        # travel end has such legs, and the router runs the Go engine.
        if sys.platform == "linux":
            share_port(sock, device or "any interface")
    return sock


# asm-generic/socket.h. The socket module does not have it.
_SO_ATTACH_REUSEPORT_CBPF = 51


def join_port(sock: socket.socket, bind: tuple[str, int], colour: str) -> None:
    """Open a port beside the process that holds it, for the frames of one colour.

    A filter in the kernel picks the process by the lowest bit of the epoch, which
    every frame carries, as colour.go does for the router. This socket is the second
    of its group, number 1, and gets its own colour. Everything else goes to number 0,
    the process that was there first, a datagram too short to be a frame included.
    When one of the two ends, the kernel gives everything to the other.

    A kernel without the filter raises, because the two would then take each other's
    frames.
    """
    wanted = {"even": 0, "odd": 1}[colour]
    program = [
        (0x30, 0, 0, HEADER_LEN - 1),  # A = the last byte of the epoch
        (0x54, 0, 0, 1),  # A &= 1
        (0x15, 0, 1, wanted),  # skip none if A is the wanted bit, else one
        (0x06, 0, 0, 1),  # answer: socket 1
        (0x06, 0, 0, 0),  # answer: socket 0
    ]
    code = ctypes.create_string_buffer(b"".join(struct.pack("HBBI", *op) for op in program))
    fprog = struct.pack("HL", len(program), ctypes.addressof(code))
    try:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
        # Nothing between these two: until the filter is on, the kernel spreads frames
        # over both processes by their source.
        sock.bind(bind)
        sock.setsockopt(socket.SOL_SOCKET, _SO_ATTACH_REUSEPORT_CBPF, fprog)
    except OSError:
        sock.close()
        raise


def share_port(sock: socket.socket, name: str) -> None:
    """Let a successor of this process open the same UDP port, so that a new
    version can start beside the one in service (#802).

    AFTER THE BIND, NEVER BEFORE. Set before it, the option would also let this
    process in beside another one, and a second start by mistake would take packets
    away unseen. This way such a start still fails with "address already in use",
    and only a process that asks to join can.

    A socket that cannot be shared still carries the bond, so a failure is only logged.
    """
    try:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
    except OSError:
        log.warning("the port on %s cannot be shared with a successor", name, exc_info=True)


def new_epoch(colour: str | None = None) -> int:
    """A random epoch for one run of a transport. Never zero, and EVEN unless it joins
    another one as "odd": the lowest bit is the colour of a version (#801), and two
    that share a port have different ones."""
    while True:
        epoch = int.from_bytes(os.urandom(4), "big") & ~1
        if epoch:
            return epoch | (colour == "odd")


class Transport:
    """Owns the sockets and runs the packet loop.

    `socket_factory` is injectable so the whole datapath can be tested without
    a network: the tests pass fakes and assert on what was sent where.
    """

    def __init__(
        self,
        local_bind: tuple[str, int],
        *,
        classifier: ClassifierConfig | None = None,
        retransmit: RetransmitConfig | None = None,
        # How many legs one DUPLICATE packet is copied onto (#51). A separate
        # argument rather than a ClassifierConfig field because the classifier
        # decides WHETHER a packet is duplicated and the scheduler decides
        # where the copies go; folding them together would put a scheduling
        # decision behind a name that says classification.
        duplicate_fanout: int = DEFAULT_DUPLICATE_FANOUT,
        adaptive_duplicate_loss_pct: float = 10.0,
        reorder_deadline_ms: int = 150,
        nack_delay_ms: int = 60,
        # THE EXPLICIT UPPER BOUND adaptive recovery may widen the reorder
        # deadline to (#62). None computes the default from
        # reorder_deadline_ms itself - see ADAPT_MAX_DEADLINE_MULTIPLIER.
        max_reorder_deadline_ms: int | None = None,
        overtake_max_bytes: int = 0,
        # #648. Hand every packet up as it arrives while exactly one leg
        # carries, instead of holding it behind a gap until the deadline.
        deliver_at_once_on_one_leg: bool = False,
        # How much of what WireGuard marks ECT(1) may go first (_fetch_local).
        # Zero ignores the mark.
        first_max_kbps: int = 0,
        roam: bool = False,
        home_downstream: bool = False,
        wg_peer: tuple[str, int] | None = None,
        socket_factory=make_udp_socket,
        # Injectable for the same reason socket_factory is: the real
        # selector is epoll-backed and rejects a fake fd, so without this
        # seam the loop could only ever be tested against real sockets.
        selector_factory=selectors.DefaultSelector,
        _clock=time.monotonic,
        # Injectable so tests can pin it; None means pick a fresh one.
        epoch: int | None = None,
        # WHICH RUNG OF THE HEADER-MAC LADDER THIS ENDPOINT STANDS ON (auth.py).
        # OFF IS THE DEFAULT AND IS BYTE-IDENTICAL TO BEFORE: every existing
        # caller and every existing test gets exactly the wire it had, so
        # merging this cannot change what either end puts on the network.
        auth_level: AuthLevel = AuthLevel.OFF,
        identity: Identity | None = None,
        # How long the stream must be silent before a frame bearing a DIFFERENT
        # epoch is allowed to replace it. Long enough that a real restart
        # clears it (the agent takes seconds to rebuild links and WireGuard
        # longer to handshake), short enough that a genuine restart is not
        # stalled for a human-noticeable time. Injectable for tests only.
        epoch_takeover_idle_s: float = EPOCH_TAKEOVER_IDLE_S,
        # Set for an end that joined another one on its port (join_port): it hears only
        # frames whose epoch has the same lowest bit as its own.
        own_colour_only: bool = False,
    ) -> None:
        self._clock = _clock
        # BOTH INCONSISTENT COMBINATIONS ARE REFUSED, not silently resolved,
        # because each one looks like a working rollout from the outside: a
        # credential with the rung left off never starts signing, and a rung
        # above off with no credential cannot verify anything. Failing at
        # construction is the only point where either is visible.
        if identity is not None and auth_level is AuthLevel.OFF:
            raise ValueError(
                "an auth identity was configured with auth level off: set the "
                "level to observe, sign or require, or pass no identity"
            )
        if identity is None and auth_level is not AuthLevel.OFF:
            raise ValueError(f"auth level {auth_level} needs an identity")
        self._auth = auth_level
        self._identity = identity
        self._epoch_takeover_idle_s = epoch_takeover_idle_s
        self._own_colour_only = own_colour_only
        # When a frame last PASSED the epoch check. Only a frame that passed
        # updates it, so a flood of rejected frames cannot hold the takeover
        # window open forever and wedge a genuine restart out.
        self._last_good_frame: float | None = None
        if auth_level is not AuthLevel.OFF and identity is not None:
            # The key id, not the key. Printed at startup because comparing it
            # across the two ends is the one-step way to tell "the MAC is
            # broken" apart from "the ends hold different key material", which
            # is the failure this rollout actually has.
            log.info(
                "header MAC %s (key %s, peer %d)", auth_level, identity.key_id(), identity.client_id
            )
        # WHICH RUN OF THIS PROCESS FRAMES BELONG TO. Random rather than a
        # counter because there is nowhere durable to keep a counter on a
        # router whose /tmp is wiped, and a repeated epoch after a reboot
        # would look like no restart at all.
        self._epoch = new_epoch() if epoch is None else epoch
        self._peer_epoch: int | None = None
        self._socket_factory = socket_factory
        # ENDPOINT ROAMING. Home hears every travel leg on one socket but keeps
        # a separate return target for each path id. Off by default: travel
        # dials fixed remotes and must not roam to a spoofed source.
        self._roam = roam
        if deliver_at_once_on_one_leg and home_downstream:
            raise ValueError(
                "deliver_at_once_on_one_leg: the home end cannot tell how many legs "
                "the far end has, so it cannot use this setting"
            )
        self._home_downstream = home_downstream
        self._last_home_probe_at = self._clock()
        # Has the far end answered any home probe since this process started?
        # Until it has, probe silence proves nothing (#334): a travel end that
        # still holds the previous home epoch drops every keepalive from this
        # one, and only a downstream DATA frame can move it to the new epoch.
        self._home_probe_answered = False
        self.scheduler = Scheduler(duplicate_fanout=duplicate_fanout)
        self._adaptive_duplicate_loss_pct = adaptive_duplicate_loss_pct
        self._last_duplicate_loss_sample = self._clock()
        self.reassembler = Reassembler(
            reorder_deadline_ms=reorder_deadline_ms,
            overtake_max_bytes=overtake_max_bytes,
            _clock=_clock,
        )
        self._deliver_at_once_on_one_leg = bool(deliver_at_once_on_one_leg)
        self.retransmit = RetransmitBuffer(retransmit, _clock=_clock)
        self.nacks = NackTracker(
            nack_delay_ms,
            # See NACK_MAX_DELAY_FRACTION: the ceiling on how long a gap may
            # wait for evidence is a property of the reorder deadline, not an
            # independent knob. An independent knob is how one number ends up
            # being asked a question it cannot answer, which is the whole shape
            # of #108.
            max_delay_ms=max(nack_delay_ms, int(reorder_deadline_ms * NACK_MAX_DELAY_FRACTION)),
            quick_delay_ms=QUICK_NACK_DELAY_MS,
            _clock=_clock,
        )
        # THE MARGIN retransmit hold_ms KEEPS ABOVE THE REORDER DEADLINE,
        # preserved rather than reset to a new constant. retransmit.py's own
        # docstring states the invariant: hold_ms "must exceed the receiver's
        # reorder deadline... but not by much" - RetransmitConfig's own
        # default hold_ms (400) against the 250ms every real caller
        # configures (agent.py, home_transport.py - this constructor's own
        # bare `reorder_deadline_ms=150` fallback above is a test-only value,
        # never what a deployment actually runs) is a 150ms margin. Clamped
        # to a small positive floor so a
        # deployment that configures hold_ms <= reorder_deadline_ms (already
        # a misconfiguration today) cannot make adaptive recovery derive a
        # hold_ms that is SHORTER than the widened deadline, which would
        # defeat retransmission outright instead of merely inheriting the
        # pre-existing misconfiguration.
        configured_hold_ms = (retransmit or RetransmitConfig()).hold_ms
        hold_margin_ms = max(20, configured_hold_ms - reorder_deadline_ms)
        self._adaptive = AdaptiveRecovery(
            baseline_deadline_ms=reorder_deadline_ms,
            hold_margin_ms=hold_margin_ms,
            nack_delay_ms=nack_delay_ms,
            max_deadline_ms=max_reorder_deadline_ms,
            _clock=_clock,
        )
        self.classifier = Classifier(classifier)
        self.stats = TransportStats()
        self._last_client_payload_at = self._clock()

        self._links: dict[int, LinkEndpoint] = {}
        self._socks: dict[int, socket.socket] = {}
        # Receive drops of leg sockets that are closed. A leg that flaps gets a
        # new socket, whose own count starts at zero.
        self._closed_leg_drops = 0
        # One token bucket per capped link. Absent means uncapped, which is
        # most links - so the send path pays one dict lookup and no arithmetic.
        self._buckets: dict[int, _TokenBucket] = {}
        # PER-LINK BYTES, which is what monthly caps have to be counted from.
        #
        # The physical interface counter cannot be used in packet mode: legs
        # share one virtual interface, and a companion leg's interface is
        # br-lan, whose counters include every byte the LAN moves. Only the
        # transport knows how many bytes went out over WHICH leg.
        # NOT _link_rx - that name is already the per-link last-receive CLOCK
        # that liveness detection reads, and reusing it would have made every
        # leg's health depend on a byte count.
        self._link_tx_bytes: dict[int, int] = {}
        self._link_rx_bytes: dict[int, int] = {}
        # PER-LINK LIVENESS, and the only honest one packet mode has.
        #
        # Route mode judges a leg by pinging THROUGH its own wg tunnel, so a
        # dead tunnel reads dead. Packet mode has no per-leg tunnel to ping
        # through, and the obvious substitute - ping the physical interface -
        # is a layer BENEATH the failure: on 2026-07-27 both tunnels sat at
        # zero bytes received while the physical links answered normally, every
        # path was promoted, and the default route went into a black hole.
        #
        # So liveness is "a frame came BACK over this leg". `_link_rx` is the
        # last time anything arrived on that link's socket and `_link_rtt` the
        # round trip of the last answered keepalive. Both are evidence from the
        # far end, which is the property the physical-interface probe lacked.
        # Gap-scan cursor. See _note_gaps: without these two, noticing gaps is
        # O(gap depth) on every single received packet (#2169).
        self._gap_high_water = -1
        self._gap_scanned_to = -1
        # Rolling mean of one loop iteration, microseconds. Emitted so a
        # datapath regression shows up as a number instead of a field trip.
        self._loop_us = 0.0
        self._link_rx: dict[int, float] = {}
        # Per leg: when this window began, its longest pause, and that of the one before.
        self._rx_gaps: dict[int, tuple[float, float, float | None]] = {}
        # peer_silent_s counts from here until the first frame arrives, so a
        # transport that has never heard its peer reports how long it has been
        # waiting rather than nothing at all.
        self._started_at = self._clock()
        self._link_rtt: dict[int, float] = {}
        self._smooth_rtt: dict[int, float] = {}
        self._quickest_judged_at = self._clock()
        # path_id -> (the router's next packet, its probe) at the last rest notice
        self._resting: dict[int, tuple[int, int]] = {}
        # The leg that came into use last, new or from rest, and when. A leg that is
        # only heard again does not count: quiet legs would drop each other in turn.
        self._came_in: tuple[int, float] | None = None
        self._link_reply_id: dict[int, int] = {}
        self._peer_rtt: dict[int, tuple[float, float]] = {}
        self._peer_probe_seq: dict[int, int] = {}
        self._peer_rtt_dirty = False
        # path_id -> {probe_id: sent_at}. Per PROBE, not per leg: a reply has
        # to be matched to the probe that caused it, or a DROPPED probe is
        # indistinguishable from a SLOW one and the leg reports one full probe
        # interval of phantom latency (#107).
        self._ka_sent: dict[int, dict[int, float]] = {}
        self._ka_probe = 0
        # path_id -> ring of the last _KA_LOSS_WINDOW keepalive outcomes,
        # True where that probe was never answered. This is what
        # link_loss_pct reports, and it exists because #107's own fix - each
        # probe carrying its own identifier - is what makes "this specific
        # probe was lost" knowable at all (#115).
        self._ka_loss: dict[int, deque[bool]] = {}
        # Adaptive fan-out needs fresh episode evidence, not the long-lived
        # loss ring used by policy across link withdrawal and re-adoption.
        self._adaptive_ka: dict[int, deque[tuple[float, bool]]] = {}
        self._adaptive_pending: dict[int, set[int]] = {}
        self._adaptive_epoch: dict[int, int] = {}
        self._adaptive_lock = threading.RLock()
        self._sel = selector_factory()
        self._running = False

        # The port WireGuard is pointed at. Its datagrams arrive here.
        self._local = socket_factory(None, local_bind)
        self._first: _FirstLane | None = None
        # Ordinary packets taken off that socket and not sent yet.
        self._waiting: deque[bytes] = deque()
        self.waiting_bytes = 0
        if first_max_kbps > 0 and sys.platform == "linux":
            self._local.setsockopt(socket.IPPROTO_IP, _IP_RECVTOS, 1)
            self._first = _FirstLane(first_max_kbps, self._clock)
        self._sel.register(self._local, selectors.EVENT_READ, ("local", None))
        # Travel side LEARNS this from the wg client's first datagram (it dials
        # an ephemeral loopback port and talks first). The home side must have
        # it PRESET: the real wg server never speaks until it receives a
        # handshake, but the home transport cannot deliver that handshake
        # without already knowing where the server is - a deadlock the loopback
        # test surfaced. So home passes the fixed wg-server endpoint here.
        self._wg_peer: tuple[str, int] | None = wg_peer

    # ---- link membership, changeable at any time ------------------------

    def add_link(self, link: LinkEndpoint) -> bool:
        """Attach a link. Safe mid-stream: sequence numbers are global, so the
        far end cannot tell the set changed. Returns True on success, False if
        the socket failed to open/bind."""
        if link.path_id in self._socks:
            self.remove_link(link.path_id)
        try:
            sock = self._socket_factory(link.device, link.listen)
        except OSError as exc:
            # A link that will not bind is simply not available yet -- an
            # unplugged dongle must not stop the bond from running.
            log.warning("link %s: cannot open socket (%s); skipping", link.name, exc)
            return False
        self._links[link.path_id] = link
        self._socks[link.path_id] = sock
        # Rebuilt on every add so a cap change takes effect on the next link
        # rebuild rather than surviving as a stale bucket from an old config.
        self._buckets.pop(link.path_id, None)
        if link.max_kbps > 0:
            self._buckets[link.path_id] = _TokenBucket(link.max_kbps)
        self._sel.register(sock, selectors.EVENT_READ, ("link", link.path_id))
        with self._adaptive_lock:
            self.scheduler.add_path(PathState(link.path_id, link.name, weight=link.weight))
        # Seed the clock so a brand-new link does not read as "stale since the
        # epoch" for the one tick before its first keepalive is answered, which
        # would evict it before it ever had a chance to prove itself.
        self._link_rx[link.path_id] = self._clock()
        log.info("link up: %s via %s -> %s", link.name, link.device or "default", link.remote)
        return True

    def link_bytes(self) -> dict[int, tuple[int, int]]:
        """Per-link estimated metered (tx, rx) totals since process start.

        Includes zippie, IPv4 and UDP bytes visible at this layer; carrier link
        framing remains unknowable. Cumulative and monotonic within a run; the
        caller accumulates DELTAS because these reset on every restart.
        """
        return {
            pid: (self._link_tx_bytes.get(pid, 0), self._link_rx_bytes.get(pid, 0))
            for pid in set(self._link_tx_bytes) | set(self._link_rx_bytes)
        }

    def remove_link(self, path_id: int) -> None:
        sock = self._socks.pop(path_id, None)
        if sock is not None:
            try:
                self._sel.unregister(sock)
            except (KeyError, ValueError):
                pass
            self._closed_leg_drops += receive_drops(sock)
            sock.close()
        self._links.pop(path_id, None)
        # Dropped with the link. A surviving bucket would silently re-apply an
        # old cap if the same path id came back with a different config.
        self._buckets.pop(path_id, None)
        self._link_rx.pop(path_id, None)
        self._rx_gaps.pop(path_id, None)
        self._resting.pop(path_id, None)
        self._link_rtt.pop(path_id, None)
        self._smooth_rtt.pop(path_id, None)
        self._peer_rtt.pop(path_id, None)
        self._peer_probe_seq.pop(path_id, None)
        with self._adaptive_lock:
            self._ka_sent.pop(path_id, None)
            self._link_reply_id.pop(path_id, None)
            self._clear_adaptive_evidence(path_id)
        # _ka_loss is DELIBERATELY NOT CLEARED HERE (#115), unlike every dict
        # above it. A bad-enough leg is dropped from the transport and
        # re-adopted a pass or two later by the SAME tier-gate cycle that
        # governs every other leg (sync_transport removes anything the tier
        # gate excludes, packet_mode_legs's DEGRADED-counts-as-alive rule lets
        # it straight back in) - and wiping the loss ring on every one of
        # those cycles was measured to erase the very reading a chronically
        # lossy leg needs: at 30% injected loss the leg oscillated through
        # ~13 DOWN passes out of 65, each one a remove_link, and the window
        # kept restarting empty on every re-add - so loss_pct read 0% far
        # more often than the leg's real behaviour justified, right when the
        # thresholds most needed the truth.
        #
        # RTT and rx-age reset because they answer "is the leg reachable
        # RIGHT NOW", and a leg deserves a fresh chance at that on every
        # re-adoption (update_rtt_ewma's docstring: "a recovered link
        # re-earns its weight from fresh evidence"). Wire loss answers a
        # different question - "how reliable has THIS PHYSICAL LEG been" -
        # and that is a property of the radio, not of the current adoption
        # episode, so forgetting it on every cycle is not a fresh chance, it
        # is amnesia that happens to favour the leg. path_id is stable for a
        # leg's whole life (LEG IDS COME FROM THE NAME, never a counter - see
        # tools/loopback_throughput.py's _ImpairingFactory for the same rule
        # applied to the impairment instrument itself, which persists its own
        # per-leg counters across exactly this cycle for exactly this reason).
        with self._adaptive_lock:
            self._clear_adaptive_evidence(path_id)
            self.scheduler.remove_path(path_id)

    def forget_link(self, path_id: int) -> None:
        """Retire everything `remove_link` deliberately KEPT for this path id.

        `remove_link` preserves `_ka_loss` on purpose (#115): a leg cycling the
        tier gate is removed and re-adopted constantly, and wiping its loss ring
        each time was measured to erase the very reading a chronically lossy leg
        needs. That retention is keyed by path id and assumes what remove_link's
        own comment states - "path_id is stable for a leg's whole life".

        This is the other half of that assumption: when a path id stops
        belonging to the leg that earned those outcomes and is handed to a
        DIFFERENT one, the ring must go. Otherwise the new leg starts life
        reading another radio's reliability instead of "no evidence yet", which
        is worse than amnesia - it is confident and wrong.

        Called ONLY on a change of owner (#163), never on the withdraw/re-adopt
        cycle, so #115's retention is untouched.
        """
        with self._adaptive_lock:
            self._ka_loss.pop(path_id, None)
            self._clear_adaptive_evidence(path_id)
        # Cumulative byte counters go too. The agent baselines usage per leg
        # NAME and re-baselines when a total goes backwards, so a stale total
        # here is survivable - but leaving it means the new leg's first delta is
        # measured against a stranger's traffic, and `link_tx_bytes` is
        # published per leg on the console where that would simply read as a
        # lie.
        self._link_tx_bytes.pop(path_id, None)
        self._link_rx_bytes.pop(path_id, None)

    def _clear_adaptive_evidence(self, path_id: int) -> None:
        with self._adaptive_lock:
            self._adaptive_epoch[path_id] = self._adaptive_epoch.get(path_id, 0) + 1
            self._adaptive_ka.pop(path_id, None)
            self._adaptive_pending.pop(path_id, None)

    def set_link_health(self, path_id: int, healthy: bool) -> None:
        with self._adaptive_lock:
            path = self.scheduler._paths.get(path_id)
            if path is not None and path.healthy != healthy:
                self._clear_adaptive_evidence(path_id)
            self.scheduler.set_healthy(path_id, healthy)

    def _pack(self, frame: Frame) -> bytes:
        """Serialise a frame at this endpoint's rung.

        EVERY send goes through here - data, keepalives, keepalive replies,
        NACKs and retransmits alike. A frame that forgot to ask would be an
        unauthenticated frame on an authenticated bond, and against a peer at
        the require rung it would simply be dropped, which presents as one
        frame type mysteriously not working.
        """
        return pack_auth(frame, self._identity, self._auth)

    def _should_skip_home_probe(self, path_id: int) -> bool:
        return self._home_downstream and (
            path_id not in self._link_rx_bytes
            or path_id in self._resting
            or not self._heard_recently(path_id)
        )

    def send_keepalives(self) -> None:
        """Probe every link, including the ones currently marked unhealthy.

        Deliberately bypasses the scheduler and calls `_send_on` per link.
        Probing only healthy links would make "unhealthy" absorbing - a leg
        demoted once could never produce the evidence needed to come back, and
        a bond that cannot recover a recovered link is not a bond.
        """
        paths = self._links if self._home_downstream else self._socks
        # With no leg carrying there is nothing to tell apart, so nothing is marked.
        carrying = None if self._home_downstream else set(self._carrying_path_ids())
        for path_id in list(paths):
            # Home's path 0 starts with the listen address as a placeholder.
            # Probe only paths that have recently sent a frame upstream.
            if self._should_skip_home_probe(path_id):
                continue
            with self._adaptive_lock:
                self._ka_probe += 1
                probe = self._ka_probe
                adaptive_epoch = self._adaptive_epoch.get(path_id, 0)
            # The probe's OWN identifier, where a data frame carries its
            # sequence. Every responder - this module and the Go datapath -
            # already echoes `seq` back unchanged, so this needs nothing new on
            # the wire and an old peer on either end still interoperates. A
            # keepalive returns before the reassembler, so a non-zero seq here
            # never touches the data stream.
            payload = b""
            if carrying and path_id not in carrying:
                payload = _PROBE_ONLY
            elif (rtt := self._link_rtt.get(path_id)) is not None:
                payload = struct.pack("!H", min(65535, max(0, round(rtt))))
            wire = self._pack(
                Frame(
                    seq=probe,
                    path_id=path_id,
                    payload=payload,
                    flags=FLAG_KEEPALIVE,
                    epoch=self._epoch,
                )
            )
            # Reserve before I/O so a concurrent receive can match an
            # immediate reply. No lock is held while calling the socket.
            with self._adaptive_lock:
                outstanding = self._ka_sent.setdefault(path_id, {})
                outstanding[probe] = self._clock()
                if self._adaptive_epoch.get(path_id, 0) == adaptive_epoch:
                    self._adaptive_pending.setdefault(path_id, set()).add(probe)
            sent = self._send_on(path_id, wire)
            with self._adaptive_lock:
                outstanding = self._ka_sent.get(path_id)
                if not sent:
                    if outstanding is not None:
                        outstanding.pop(probe, None)
                    pending = self._adaptive_pending.get(path_id)
                    if pending is not None:
                        pending.discard(probe)
                elif outstanding is not None:
                    # A probe older than eight newer ones is counted as lost.
                    while len(outstanding) > _KA_OUTSTANDING_MAX:
                        expired = next(iter(outstanding))
                        outstanding.pop(expired)
                        self._note_ka_outcome(path_id, lost=True, probe=expired)

    def _note_ka_outcome(self, path_id: int, *, lost: bool, probe: int | None = None) -> None:
        with self._adaptive_lock:
            self._ka_loss.setdefault(path_id, deque(maxlen=_KA_LOSS_WINDOW)).append(lost)
            pending = self._adaptive_pending.get(path_id)
            if pending is None or probe not in pending:
                return
            pending.remove(probe)
            now = self._clock()
            recent = self._adaptive_ka.setdefault(path_id, deque(maxlen=_KA_LOSS_WINDOW))
            if recent and now - recent[-1][0] >= PEER_SILENT_S:
                recent.clear()
            recent.append((now, lost))

    def link_rx_age_s(self, path_id: int) -> float | None:
        """Seconds since anything arrived on this leg; None if unknown."""
        last = self._link_rx.get(path_id)
        return None if last is None else self._clock() - last

    def peer_silent_s(self) -> float:
        """Seconds since the most recent frame arrived on ANY leg.

        The duration that separates "the peer is gone" from "nobody is
        browsing" (#4, see PEER_SILENT_S): the other end probes every leg at
        least every 2 s whether or not anyone is using the bond, so this stays
        near zero for as long as the peer can reach us on any leg at all,
        and only climbs when it cannot. Counted from construction while no
        leg has been heard from, so it is always a number a monitor can
        compare - a missing field alerts nobody.
        """
        last = max(self._link_rx.values(), default=self._started_at)
        return max(0.0, self._clock() - last)

    def _heard_recently(self, path_id: int) -> bool:
        age = self.link_rx_age_s(path_id)
        return age is not None and age < PEER_SILENT_S

    def link_rtt_ms(self, path_id: int) -> float | None:
        """RTT of the last ANSWERED keepalive on this leg, if there was one."""
        return self._link_rtt.get(path_id)

    def link_reply_id(self, path_id: int) -> int | None:
        """The last matched probe, independent of its cached round trip."""
        with self._adaptive_lock:
            return self._link_reply_id.get(path_id)

    def link_loss_pct(self, path_id: int) -> float | None:
        """Fraction of this leg's last _KA_LOSS_WINDOW keepalive probes that
        went unanswered, as a percentage 0..100. None until at least one has
        been resolved - answered, or given up on - which matches
        link_rtt_ms's own rule that absence of evidence must not be reported
        as a number (#115).

        THIS IS WIRE LOSS ON THE LEG, DELIBERATELY NOT PAYLOAD DELIVERY. A
        keepalive is an ordinary datagram on the same per-leg socket as data,
        dropped (or not) by the same underlying process, so whether THIS ONE
        arrived is a fair sample of whether the leg's frames arrive at all -
        independent of whatever the reassembler and retransmit ring manage to
        recover afterwards.

        Payload delivery is the wrong number for a shed decision to act on,
        because recovering from loss is the bond's entire job: a leg that
        drops 30% of its frames but has every one retransmitted onto a
        healthy leg still delivers 100% of its PAYLOADS end to end, and a
        metric built from that reads a failing leg as a perfect one right up
        until the healthy leg it depends on runs out of room. Wire loss still
        shows the 30%, because a retransmit goes out on a DIFFERENT leg
        (_answer_nack excludes the one that lost it) and never touches this
        leg's own count - so this number is exactly "how much is THIS leg
        costing the bond", which is the question failover_loss_pct and
        degraded_loss_pct exist to answer.

        A SAMPLE, not a census: one probe per interval rather than every
        frame, so a burst of loss between two probes is invisible until the
        next one. Cheap and coarse, and it composes with #109's per-probe
        identifiers, which is what makes "this specific probe was lost"
        knowable here at all.
        """
        with self._adaptive_lock:
            outcomes = self._ka_loss.get(path_id)
            if not outcomes:
                return None
            return 100.0 * sum(outcomes) / len(outcomes)

    def link_loss_resolution_pct(self, path_id: int) -> float | None:
        """The smallest non-zero value link_loss_pct can currently return.

        `100 / n` for a window holding n resolved outcomes, and it matters
        because the window FILLS one probe at a time (#237). Early in a leg's
        life the denominator is tiny, so the smallest step the reading can take
        is enormous:

            1 lost of 1   -> 100.0%
            1 lost of 3   ->  33.3%
            1 lost of 20  ->   5.0%

        At those sizes a single unlucky probe - one packet, on any ordinary
        wireless link - is arithmetically indistinguishable from a leg sitting
        at the degraded threshold. Reporting it as a percentage is reporting
        the RESOLUTION, not the loss.

        EXPOSED RATHER THAN ACTED ON, deliberately. Transport does not know
        what thresholds anybody compares this against and should not: the
        policy owns degraded_loss_pct and failover_loss_pct, so the caller that
        knows them decides when the window is too coarse to judge. Keeping the
        decision there also leaves link_loss_pct itself unchanged, so what the
        console displays means exactly what it did before.
        """
        with self._adaptive_lock:
            outcomes = self._ka_loss.get(path_id)
            if not outcomes:
                return None
            return 100.0 / len(outcomes)

    def set_link_weight(self, path_id: int, weight: int) -> None:
        with self._adaptive_lock:
            path = self.scheduler._paths.get(path_id)
            if path is not None and (path.weight > 0) != (weight > 0):
                self._clear_adaptive_evidence(path_id)
            self.scheduler.set_weight(path_id, weight)

    # ---- send / receive --------------------------------------------------

    def _send_on(self, path_id: int, wire: bytes) -> bool:
        sock = self._socks.get(path_id)
        link = self._links.get(path_id)
        # Home has one listening socket shared by every travel path. Logical
        # links are keyed by path id; the socket stays registered under 0.
        if self._roam and sock is None:
            sock = self._socks.get(0)
        if sock is None or link is None:
            return False
        # THE CAP BITES HERE, after every scheduling decision, so nothing can
        # route around it. A refused frame is dropped rather than queued: the
        # scheduler has other legs, and a queue on a deliberately-tiny link is
        # a queue that never drains.
        bucket = self._buckets.get(path_id)
        if bucket is not None and not bucket.allow(len(wire)):
            self.stats.rate_limited += 1
            return False
        try:
            sock.sendto(wire, link.remote)
            self.stats.sent += 1
            self._link_tx_bytes[path_id] = (
                self._link_tx_bytes.get(path_id, 0) + len(wire) + _IPV4_UDP_HEADER_BYTES
            )
            return True
        except OSError as exc:
            self.stats.send_errors += 1
            log.debug("send failed on %s: %s", link.name, exc)
            if exc.errno in (errno.EAGAIN, errno.ENOBUFS):
                # The leg works and has more to send than it can carry. This frame
                # goes over another carrying leg or is lost, and the next one tries
                # again: taken off here, the leg would carry nothing until a frame
                # came in, and a burst lost all but its first 50 ms (#750).
                self.stats.send_buffer_full += 1
                return False
            # Expected whenever a link drops mid-flight. Mark it unhealthy so
            # the scheduler stops choosing it, and carry on -- one dead link is
            # the situation this whole system exists to survive.
            self.set_link_health(path_id, False)
            return False

    def _send_backup(
        self, seq: int, payload: bytes, attempted: set[int], flags: int = 0
    ) -> int | None:
        # The strongest leg first: after a full buffer this is no single frame but
        # all that the other leg cannot carry (#750).
        with self._adaptive_lock:
            ranked = sorted(self.scheduler.carrying_paths, key=lambda path: -path.weight)
        for backup_id in [path.path_id for path in ranked]:
            if backup_id in attempted:
                continue
            wire = self._pack(
                Frame(
                    seq=seq,
                    path_id=backup_id,
                    payload=payload,
                    flags=flags,
                    epoch=self._epoch,
                )
            )
            if self._send_on(backup_id, wire):
                return backup_id
        return None

    def _fetch_local(self) -> None:
        """Empty WireGuard's socket: marked packets leave now, the others wait here.

        A download fills this socket with hundreds of packets in front of the loop,
        and the kernel hands them out in order only.
        """
        while len(self._waiting) < WAITING_MAX:
            try:
                raw, notes, _flags, addr = self._local.recvmsg(_RECV_MAX, 64)
            except OSError:
                return
            self._wg_peer = addr
            marked = any(
                level == socket.IPPROTO_IP and kind == socket.IP_TOS and data[0] & 0x03 == 0x01
                for level, kind, data in notes
            )
            if marked and self._first.admit(len(raw)):
                self.send_payload(raw, first=True)
            else:
                self._waiting.append(raw)
                self.waiting_bytes += len(raw)

    def _send_waiting(self) -> None:
        for _ in range(min(RECV_BATCH, len(self._waiting))):
            raw = self._waiting.popleft()
            self.waiting_bytes -= len(raw)
            self.send_payload(raw)

    def send_payload(self, payload: bytes, *, first: bool = False) -> int:
        """Frame a WireGuard datagram and put it on the wire. Returns copies sent."""
        client_bytes = _wireguard_client_bytes_estimate(payload)
        overhead = client_bytes is None and not self._home_downstream
        if client_bytes is not None:
            self._last_client_payload_at = self._clock()
        with self._adaptive_lock:
            mode = self.classifier.mode_for(
                # Whatever its size, like the smallest: on the quickest leg.
                0 if first else len(payload),
                paths_available=self.scheduler.healthy_path_count,
                overhead=overhead,
                quickest_known=self.scheduler.quickest is not None,
            )
            targets = self.scheduler.select(mode)
            if not targets:
                self.stats.no_path += 1
                return 0
            seq = self.scheduler.next_seq()

        flags = FLAG_FIRST if first else 0
        self.stats.sent_first += first
        if len(targets) > 1:
            flags |= FLAG_DUPLICATE
        sent = 0
        first_sent_path: int | None = None
        for path_id in targets:
            wire = self._pack(
                Frame(
                    seq=seq,
                    path_id=path_id,
                    payload=payload,
                    flags=flags,
                    epoch=self._epoch,
                )
            )
            if self._send_on(path_id, wire):
                sent += 1
                if first_sent_path is None:
                    first_sent_path = path_id
        if sent == 0:
            first_sent_path = self._send_backup(seq, payload, set(targets), flags & FLAG_FIRST)
            if first_sent_path is not None:
                sent = 1
        if sent and client_bytes is not None:
            self.stats.client_payload_tx_bytes += client_bytes
        recorded_path = first_sent_path if first_sent_path is not None else targets[0]
        self.retransmit.record(seq, payload, recorded_path)
        return sent

    def _healthy_path_ids(self) -> list[int]:
        with self._adaptive_lock:
            return [path.path_id for path in self.scheduler.carrying_paths]

    def _carrying_path_ids(self) -> list[int]:
        with self._adaptive_lock:
            return [path.path_id for path in self.scheduler.carrying_paths]

    def _send_nack(self, seq: int, healthy_paths: list[int] | None = None) -> None:
        """Ask the far end for a missing sequence, on any healthy link."""
        paths = self._healthy_path_ids() if healthy_paths is None else healthy_paths
        for path_id in paths:
            frame = self._pack(
                Frame(
                    seq=seq,
                    path_id=path_id,
                    payload=b"",
                    flags=FLAG_NACK,
                    epoch=self._epoch,
                )
            )
            if self._send_on(path_id, frame):
                return

    def _answer_nack(self, seq: int) -> None:
        answer = self.retransmit.on_nack(seq)
        if answer is None:
            return
        payload, avoid = answer
        # Resending down the link that just lost it turns one loss into three.
        carrying = self._carrying_path_ids()
        candidates = [path_id for path_id in carrying if path_id != avoid]
        if avoid in carrying:
            candidates.append(avoid)
        for path_id in candidates:
            wire = self._pack(
                Frame(
                    seq=seq,
                    path_id=path_id,
                    payload=payload,
                    flags=FLAG_RETRANSMIT,
                    epoch=self._epoch,
                )
            )
            if self._send_on(path_id, wire):
                return

    def _on_link_data(
        self, raw: bytes, path_id: int | None = None, addr: tuple[str, int] | None = None
    ) -> list[bytes]:
        """Handle one datagram off a link socket. Returns payloads to deliver.

        THIS FUNCTION IS THE ORDER, AND ONLY THE ORDER. Each decision it
        makes lives in a helper named for the decision, so the security of
        the receive path can be audited by reading this body top to bottom:

          1. `_verify_mac`         the rung ladder; a forgery stops here
          2. `_pass_epoch_gate`    the epoch gate; a stranger stops here
          3. `_roam_link`          ONLY on the far side of both gates
          4. `_credit_leg`         liveness, also only on the far side
          5. `_answer_control`     NACK and keepalive replies, both gated
          6. the data path         reassembly and gap tracking

        `addr` is the UDP source. It is taken here rather than acted on by the
        caller because ROAMING TO IT IS A SIDE EFFECT THAT MUST BE GATED, and
        the gate is step 2 - see `_pass_epoch_gate` for what it guards.
        """
        frame = self._verify_mac(raw)
        if frame is None:
            return []
        self.stats.received += 1
        if not self._pass_epoch_gate(frame, frame.path_id if self._roam else path_id):
            return []

        # On home, the selector can identify only the one listening socket.
        # The frame header carries the travel leg identity that controls use
        # for replies and per-leg accounting. Travel keeps its socket identity.
        if self._roam and path_id is not None:
            path_id = frame.path_id

        # FOLLOW THE TRAVEL ROUTER AS IT MOVES BETWEEN ISPs - but only now, on
        # the far side of the gate. This used to happen in run_once BEFORE the
        # frame was parsed at all, so one unauthenticated 17-byte datagram
        # repointed every reply at whoever sent it.
        if self._roam and addr is not None and path_id is not None:
            self._roam_link(path_id, addr)
        if path_id is not None:
            self._credit_leg(path_id, len(raw), resting=self._note_rest(path_id, frame))
        if self._answer_control(frame, path_id):
            return []

        # The frame's OWN path_id, not the socket it turned up on. Home listens
        # on one socket and every travel leg sprays to it, so the arriving socket
        # says "wan" for all of them; the sender's leg id is the only per-leg
        # identity this end has, and it is what the forward-progress rule in
        # NackTracker.due is keyed on.
        #
        # None for a resend, because it proves nothing about the leg it came in
        # on: it was deliberately routed AWAY from the leg that lost it, so it
        # carries a sequence that leg's own traffic has not reached yet. See
        # FLAG_RETRANSMIT.
        reanchors_before = self.reassembler.stats.reanchors
        implausible_before = self.reassembler.stats.implausible_seq
        self.reassembler.deliver_at_once = self._deliver_at_once()
        delivered = self.reassembler.push(frame)
        if self.reassembler.stats.reanchors != reanchors_before:
            self._reset_gap_tracking()
        if self.reassembler.stats.implausible_seq == implausible_before:
            self.nacks.resolve(
                frame.seq,
                None
                if frame.flags & (FLAG_RETRANSMIT | _LEGACY_PYTHON_RETRANSMIT)
                else frame.path_id,
            )
            self._note_gaps(frame.seq)
        return delivered

    def _verify_mac(self, raw: bytes) -> Frame | None:
        """MAC VERIFICATION: the rung ladder (auth.py). Owns the decision
        "is this frame authentic under the rung this end stands on", and
        the stats that let the three ways of failing it be told apart.

        First in the order because it is the only step that can refuse a
        frame on evidence rather than heuristics: at the require rung nothing
        unsigned gets past it, and everything after it becomes a second line
        of defense instead of the only one. At off and observe it verifies
        nothing, which is why the epoch gate after it exists at all.

        Returns the frame, or None when the datagram was dropped.
        """
        try:
            # At the off rung this IS Frame.unpack, so the existing wire path
            # is unchanged. Above it a v3 frame is verified against the shared
            # key and a v2 frame is accepted only while the rung still
            # tolerates legacy, which is what carries a mixed-version bond.
            frame, authed = unpack_auth(raw, self._identity, self._auth)
        except UnauthenticatedError as exc:
            # A forgery, a key mismatch, or a peer that has not moved up the
            # ladder yet. Counted apart from malformed input so the three can
            # be told apart from outside the process.
            self.stats.mac_rejected += 1
            log.debug("dropping unauthenticated frame: %s", exc)
            return None
        except DatapathError as exc:
            # Bytes off the internet: malformed input is expected, not a bug.
            self.stats.malformed += 1
            log.debug("dropping malformed frame: %s", exc)
            return None

        if self._auth is not AuthLevel.OFF:
            if authed:
                self.stats.mac_verified += 1
            else:
                self.stats.mac_legacy += 1
        return frame

    def _pass_epoch_gate(self, frame: Frame, path_id: int | None = None) -> bool:
        """THE EPOCH GATE. Owns the decision "does this frame belong to the
        stream this end is on, or is it a stranger's". Runs at every rung
        including off, and BEFORE roaming, NACK answers and keepalive
        replies, because it is the only thing standing between those three
        side effects and anyone on the internet until the require rung.

        Returns True when the frame may act on this end. Only a frame that
        passes refreshes `_last_good_frame`, so a flood of rejected frames
        cannot hold the takeover window open and wedge a genuine restart out.

        NOTHING PAST THIS GATE IS AUTHENTICATED AT THE OFF AND OBSERVE RUNGS,
        so be careful what a stranger's packet is allowed to do. At the
        require rung `_verify_mac` has already refused every unsigned frame,
        and the epoch heuristics here become a second line rather than the
        only one.

        This is a public UDP port. Anyone can send a well-formed 17-byte
        header, and without this gate the only thing separating a real peer
        from an attacker is nothing at all. Three side effects have to be
        gated or a single spoofed datagram is enough to take the tunnel:

          roaming        - moves where every reply goes, i.e. hands the
                           tunnel to whoever spoke last (hijack)
          NACK answers   - 17 bytes in, up to ~1400 out, to a source we never
                           verified (an ~80x reflector)
          keepalive rep. - a smaller reflector on the same principle

        The epoch is trust-on-first-use and only a real peer can plausibly
        guess it once established, so a running tunnel cannot be stolen
        without 32 bits of luck. A restart is still honored, but ONLY FROM A
        DATA FRAME and only once the current stream has actually gone quiet -
        otherwise an attacker flips the epoch repeatedly and resets the
        stream at will, which is a denial of service even without a hijack.

        WHY A KEEPALIVE MAY NOT CLAIM A RESTART, given that a keepalive is
        exactly what arrives first after one: because a keepalive is the
        cheapest frame to forge and the one an attacker would choose. The
        real peer's WireGuard keeps a persistent keepalive running, so DATA
        follows within seconds and takes over then; the cost of the rule is a
        few seconds of a restart not being believed, and the cost of not
        having it is that 17 bytes resets the stream.

        ...EXCEPT A REPLY TO A PROBE THIS END HAS OUTSTANDING (#334). The
        "DATA follows within seconds" premise holds only when the restarted
        end is the one that initiates. A restarted HOME is not: its wg server
        only answers, and the travel agent withdraws the bonded route once
        every leg reads silent, so no tunnel data ever crosses to provoke an
        answer. Live 2026-10-25: home restarted at 09:10:32 ET, travel
        withdrew the route 30 s later, and the bond stayed down until travel
        restarted. A reply that echoes the id of a probe this end sent on that
        same leg is not a blind forgery: the forger has to know which probe
        is outstanding. It still waits for the takeover window, and a
        reply triggers no send, so it is no reflector.
        """
        if self._own_colour_only and (frame.epoch ^ self._epoch) & 1:
            # Handed over between the bind and the filter. The first epoch heard is
            # believed, so this one would have the end follow the wrong far end.
            self.stats.unauthenticated += 1
            return False
        known = self._peer_epoch is not None and frame.epoch == self._peer_epoch
        if not known and not self._adopt_epoch(frame, path_id):
            # Wrong epoch on a live tunnel: someone else's packet.
            self.stats.unauthenticated += 1
            log.debug(
                "dropping frame with epoch %d (stream is on %d)", frame.epoch, self._peer_epoch
            )
            return False
        self._last_good_frame = self._clock()
        return True

    def _adopt_epoch(self, frame: Frame, path_id: int | None = None) -> bool:
        """The half of the epoch gate that decides whether an UNKNOWN epoch
        is a peer restart to follow or a stranger to drop. Split from
        `_pass_epoch_gate` so the gate's own body reads as one rule: a known
        epoch passes, an unknown one passes only if this says so.

        Trust on first use: with no stream established the first frame is
        believed whatever it is. After that, only a data frame or a reply to
        a probe outstanding on that leg (never an unsolicited keepalive or a
        NACK, the two cheapest things to forge), and only once the current
        stream has gone quiet for the takeover window.

        Returns True when the frame's epoch is now the stream's epoch.
        """
        idle = (
            self._last_good_frame is None
            or self._clock() - self._last_good_frame > self._epoch_takeover_idle_s
        )
        first_ever = self._peer_epoch is None
        data = not frame.is_keepalive and not (frame.flags & FLAG_NACK)
        with self._adaptive_lock:
            answered = (
                frame.is_keepalive
                and frame.is_keepalive_reply
                and path_id is not None
                and frame.seq in self._ka_sent.get(path_id, {})
            )
        takeover = (data or answered) and idle
        if not first_ever and not takeover:
            return False
        if not first_ever:
            log.info(
                "peer restarted (epoch %d -> %d); resetting stream", self._peer_epoch, frame.epoch
            )
            self.reassembler.reset_stream()
            self._reset_gap_tracking()
            self._resting.clear()  # its numbers start over
            self._peer_rtt.clear()
            self._peer_probe_seq.clear()
            self._peer_rtt_dirty = False
            keep_probe = (path_id, frame.seq) if answered and path_id is not None else None
            self._reset_probe_state_for_epoch(keep_probe)
            if self._home_downstream and path_id is not None:
                # The other legs still have the addresses of sockets that died
                # with the old stream: send nothing there until they are heard.
                self._came_in = path_id, self._clock()
        self._peer_epoch = frame.epoch
        return True

    def _reset_probe_state_for_epoch(self, keep_probe: tuple[int, int] | None = None) -> None:
        """Clear stale outstanding probes and adaptive evidence on peer restart.

        When a keepalive reply itself triggered epoch adoption, preserve only
        that matched probe so `_note_keepalive_reply` still records its RTT.
        """
        with self._adaptive_lock:
            preserved: float | None = None
            if keep_probe is not None:
                keep_path, keep_seq = keep_probe
                preserved = self._ka_sent.get(keep_path, {}).get(keep_seq)
            affected = (
                set(self._ka_sent)
                | set(self._adaptive_ka)
                | set(self._adaptive_pending)
                | set(self._links)
            )
            self._ka_sent.clear()
            self._link_reply_id.clear()
            for pid in affected:
                self._clear_adaptive_evidence(pid)
            if keep_probe is not None and preserved is not None:
                self._ka_sent[keep_probe[0]] = {keep_probe[1]: preserved}

    def _credit_leg(self, path_id: int, wire_len: int, *, resting: bool = False) -> None:
        """Owns the decision "this leg round-trips". Sits after the gate
        because a stranger's datagram must not keep a dead leg looking alive,
        and BEFORE the frame type is inspected: any well-formed frame proves
        the leg, whether it is a keepalive answer or ordinary tunnel data -
        and on a busy bond real data is the more common proof. Judging
        liveness on keepalives alone would call a leg dead while it was
        carrying traffic.
        """
        fresh = path_id not in self._link_rx
        now = self._clock()
        self._note_gap(path_id, now)
        self._link_rx[path_id] = now
        # Estimated bytes the metered IP link carried. The socket exposes
        # UDP payload only, so add its fixed IPv4+UDP headers; the payload
        # after reassembly would also miss every zippie header and duplicate.
        self._link_rx_bytes[path_id] = (
            self._link_rx_bytes.get(path_id, 0) + wire_len + _IPV4_UDP_HEADER_BYTES
        )
        if resting:
            self._rest_leg(path_id)
            return
        self._replace_silent_legs()
        # RECEIVING IS PROOF, so it must be able to UNDO a demotion.
        #
        # `_send_on` marks a link unhealthy on any send error, and nothing
        # on the home side ever marks it back: only the travel agent drives
        # set_link_health, from probes it runs against its own legs. So one
        # transient failure - a roam to an address that had already gone
        # away, or the placeholder remote at startup - left home unable to
        # send for the rest of the process's life.
        #
        # It hid because keepalive replies bypass the scheduler entirely
        # and go out through _send_on directly. Captured at home
        # 2026-08-02: every 17-byte keepalive answered, every 165-byte data
        # frame silently dropped, while the wg server was visibly replying
        # on loopback. The bond looked alive from both ends and moved
        # nothing.
        with self._adaptive_lock:
            path = self.scheduler._paths.get(path_id)
            if (
                path is None
                or (path.weight <= 0 and not self._home_downstream)
                or (path.healthy and not fresh)
            ):
                return
        if not self._home_downstream:
            self.set_link_health(path_id, True)
        elif not self._home_probe_overdue(path_id):
            self.set_link_health(path_id, True)
            if fresh:
                self._came_in = path_id, self._clock()
                self._replace_silent_legs()

    def _note_gap(self, path_id: int, now: float) -> None:
        gap = now - self._link_rx.get(path_id, now)
        began, longest, before = self._rx_gaps.get(path_id, (now, 0.0, None))
        if now - began >= GAP_WINDOW_S:
            began, longest, before = now, 0.0, max(longest, gap)
        self._rx_gaps[path_id] = began, max(longest, gap), before

    def _usual_gap_s(self, path_id: int) -> float | None:
        """The longest pause between two frames of this leg in the last seconds."""
        _began, longest, before = self._rx_gaps.get(path_id, (0.0, 0.0, None))
        return None if before is None else max(longest, before)

    def _note_rest(self, path_id: int, frame: Frame) -> bool:
        """Does the router leave this leg out, as far as this frame can say?

        A frame that left before the last notice may arrive after it. Taken for a new
        use, it would keep home sending on a reserve with a data limit, and the router
        has no notice left to send. Answers and requests say nothing about use.
        """
        if not self._home_downstream:
            return False
        if frame.is_keepalive and len(frame.payload) == _REST.size and frame.payload[0] == 0:
            self._resting[path_id] = (_REST.unpack(frame.payload)[1], frame.seq)
            return True
        if path_id not in self._resting:
            return False
        next_seq, probe = self._resting[path_id]
        if frame.is_keepalive:
            late = frame.is_keepalive_reply or frame.seq <= probe
        else:
            late = bool(frame.flags & FLAG_NACK) or frame.seq < next_seq
        if late:
            return True
        del self._resting[path_id]
        self._came_in = path_id, self._clock()
        return False

    def _rest_leg(self, path_id: int) -> None:
        """The router keeps this leg in reserve: send nothing on it, not even a probe.

        A probe would stay unanswered, and that would hold the leg down at the
        moment it is needed again.
        """
        if self._came_in is not None and self._came_in[0] == path_id:
            self._came_in = None
        self.set_link_health(path_id, False)
        with self._adaptive_lock:
            self._ka_sent.pop(path_id, None)

    def _replace_silent_legs(self) -> None:
        """Stop sending into legs that went silent before the newest one came into use.

        The router brings a reserve in when the other legs stop answering, and home
        would otherwise share its downstream with them for seconds more. Any frame
        on such a leg puts it back.
        """
        if self._came_in is None:
            return
        path_id, since = self._came_in
        now = self._clock()
        if now - since > REPLACE_FOR_S:
            self._came_in = None
            return
        for other, heard in list(self._link_rx.items()):
            if other != path_id and heard <= since and now - heard > REPLACED_SILENT_S:
                self.set_link_health(other, False)

    def _home_probe_overdue(self, path_id: int) -> bool:
        """True when this path's probes have gone unanswered long enough to
        stand it down.

        NEVER BEFORE THE FAR END HAS ANSWERED ONE (#334). A restarted home has
        a new epoch, and the travel epoch gate refuses a new epoch carried by a
        keepalive: only a data frame may claim a restart. Standing paths down
        on probe silence then drops every downstream data frame with no_path,
        so the frame that would let travel adopt the new epoch is never sent
        and both ends wait on each other forever. Live 2026-10-18 to 10-25:
        travel rejected 100% of home frames, home sent 0 downstream bytes.
        Until a probe is answered, upstream receipt is the health signal, as
        it was before #293.
        """
        if not self._home_probe_answered:
            return False
        with self._adaptive_lock:
            outstanding = self._ka_sent.get(path_id, {})
            return (
                len(outstanding) >= 3
                and self._clock() - next(iter(outstanding.values())) >= HOME_STANDDOWN_S
            )

    def _note_peer_probe(self, frame: Frame, path_id: int) -> None:
        """What the other end says about this leg on its own probe.

        A probe that arrives out of order is still answered, but an older word must
        not undo a newer one. Old peers number every probe zero, so equal counts.
        """
        if frame.seq < self._peer_probe_seq.get(path_id, 0):
            return
        self._peer_probe_seq[path_id] = frame.seq
        if len(frame.payload) == 2:
            rtt_ms = struct.unpack("!H", frame.payload)[0]
            self._peer_rtt[path_id] = (rtt_ms, self._clock())
            self._peer_rtt_dirty = True
            if self._home_downstream:
                # Travel measured this path's round trip. Give slow paths
                # a smaller share while retaining a positive recovery
                # share for every path still sending frames upstream.
                self.set_link_weight(path_id, max(1, 5000 // max(50, rtt_ms)))
        elif not self._home_downstream:
            return
        elif frame.payload == _PROBE_ONLY:
            # It stays healthy: probed, and the scheduler's last resort.
            self._peer_rtt.pop(path_id, None)
            self.set_link_weight(path_id, 0)
        elif not frame.payload and path_id in self._links:
            # Back in use, with no round trip known yet.
            path = self.scheduler._paths.get(path_id)
            if path is not None and path.weight <= 0:
                self.set_link_weight(path_id, self._links[path_id].weight)

    def _answer_control(self, frame: Frame, path_id: int | None) -> bool:
        """CONTROL-FRAME REPLIES: NACK answers and keepalives. Owns the
        decision "is this a control frame, and what does it get back".

        Sits after the epoch gate because both replies are reflectors - a
        NACK answer is ~80x the bytes it cost the sender - and this is the
        only place they are emitted, so the gate's position ahead of this
        call is what makes them safe to send at all.

        Returns True when the frame was a control frame and has been dealt
        with; the caller must then not treat it as data.
        """
        if frame.flags & FLAG_NACK:
            self.stats.nacks_received += 1
            self._answer_nack(frame.seq)
            return True
        if not frame.is_keepalive:
            return False
        if frame.is_keepalive_reply:
            if path_id is not None:
                self._note_keepalive_reply(frame.seq, path_id)
        elif path_id is not None:
            self._note_peer_probe(frame, path_id)
            # Answer on the SAME leg it arrived on. Replying over whichever
            # link the scheduler happens to like would measure that link
            # instead, and the answer would prove nothing about the leg
            # being probed.
            self._send_on(
                path_id,
                self._pack(
                    Frame(
                        seq=frame.seq,
                        path_id=path_id,
                        payload=b"",
                        flags=FLAG_KEEPALIVE | FLAG_KEEPALIVE_REPLY,
                        epoch=self._epoch,
                    )
                ),
            )
        return True

    def _note_keepalive_reply(self, probe: int, path_id: int) -> None:
        """Match an answered probe to the one that caused it and settle the
        leg's RTT and loss window. Per PROBE, not per leg (#107): a reply
        has to be matched to the probe that caused it, or a DROPPED probe is
        indistinguishable from a SLOW one.
        """
        with self._adaptive_lock:
            outstanding = self._ka_sent.get(path_id)
            sent = outstanding.pop(probe, None) if outstanding else None
            if sent is None:
                return
            rtt = self._link_rtt[path_id] = (self._clock() - sent) * 1000.0
            smooth = self._smooth_rtt.get(path_id, rtt)
            self._smooth_rtt[path_id] = smooth + (rtt - smooth) / 4
            self._link_reply_id[path_id] = probe
            self._note_ka_outcome(path_id, lost=False, probe=probe)
            if self._home_downstream:
                self._home_probe_answered = True
                self.set_link_health(path_id, True)
            # Anything older than the probe just answered is LOST, not
            # merely slow - the far end answers in order on a given
            # leg. Dropping them stops a stale timestamp being matched
            # later and reported as a huge round trip, and each one
            # counts against this leg's loss window (#115).
            for older in [p for p in outstanding if p < probe]:
                outstanding.pop(older, None)
                self._note_ka_outcome(path_id, lost=True, probe=older)

    def _note_gaps(self, seq: int) -> None:
        """Register missing sequences so they can be asked for once they are
        genuinely late rather than merely out of order.

        AMORTISED O(1) PER PACKET, AND IT USED TO BE O(GAP DEPTH).

        This runs on EVERY received data frame. The original rebuilt the whole
        missing set from scratch each time - `max(buffer)` plus a comprehension
        over `range(next_seq, highest)` - so the cost of handling one packet
        grew with how deep the open gap was. Measured on the GL-MT3000
        2026-08-03:

            gap depth   10  ->   320 us/pkt   (ceiling 31.6 Mbit/s)
            gap depth  100  ->   627 us/pkt   (ceiling 16.1 Mbit/s)
            gap depth  500  ->  2169 us/pkt   (ceiling  4.7 Mbit/s)
            gap depth 2000  ->  8047 us/pkt   (ceiling  1.3 Mbit/s)

        And it was self-reinforcing: a deeper gap slowed every packet, which
        let more packets queue, which deepened the gap. It settled wherever
        arrival rate balanced, pinning the tunnel near 5 Mbit/s on a leg
        measured at 25 - independent of leg count, stream count or link
        quality, which is exactly why it looked like a law of nature (#2169).

        The fix is that a sequence only needs looking at ONCE. Gaps open at
        the top, as higher sequences arrive, and close at the bottom, as
        `_next_seq` advances; a filled gap is already handled by
        `nacks.resolve()` on the arriving frame. So track a high-water mark
        and a scan cursor, and only ever walk the strip between them.
        """
        r = self.reassembler
        nxt = r._next_seq
        if nxt is None:
            return
        if self._gap_high_water - nxt > MAX_FORWARD_JUMP:
            self._reset_gap_tracking()
        if seq - nxt > MAX_FORWARD_JUMP:
            return

        if seq > self._gap_high_water:
            self._gap_high_water = seq

        # The stream rewound (origin grace) or restarted; anything previously
        # scanned is meaningless against the new numbering.
        if self._gap_scanned_to < nxt - 1:
            self._gap_scanned_to = nxt - 1

        start = self._gap_scanned_to + 1
        end = self._gap_high_water  # the high water itself is present
        if end > start:
            # BOUNDED PER CALL, because ONE datagram can move the high-water
            # mark arbitrarily far and the strip below it is then enumerated in
            # a single list comprehension. A leg dumping a second of traffic
            # produced a 539,284-deep strip on the loopback harness, and the
            # amortised-O(1) argument above is no comfort when the amortising
            # happens inside one packet's handling (#22).
            #
            # The NEWEST end of the strip is kept rather than the oldest,
            # deliberately. The sender's ring holds the most recent 512 packets
            # for 400 ms, so a NACK for anything older comes back unanswerable
            # by construction; and nothing waits longer for it either, because
            # the reorder deadline releases the gap regardless. Skipping ahead
            # costs nothing real and bounds the work. Go has had this bound
            # since it was written (MaxForwardJump); Python had none.
            if end - start > MAX_GAP_SCAN:
                start = end - MAX_GAP_SCAN
            buf = r._buffer
            missing = [s for s in range(start, end) if s not in buf]
            if missing:
                self.nacks.note_gap(missing)
            self._gap_scanned_to = end - 1

        self.nacks.forget_before(nxt)

    def _reset_gap_tracking(self) -> None:
        """Forget the scan cursor. The peer restarted, so sequence numbers no
        longer mean what they did and a stale high-water mark would suppress
        every gap below it."""
        self._gap_high_water = -1
        self._gap_scanned_to = -1
        # Same reason, one layer along: the tracker's pending set, its purge
        # cursor and its per-leg marks are all sequence numbers from a stream
        # that no longer exists. The marks are the ones that bite - carried
        # over they sit above every sequence in the new stream and wave every
        # gap straight through.
        self.nacks.reset_stream()

    def gap_depth(self) -> int:
        """How far the highest seen sequence runs ahead of the next one owed.

        The number that drove #2169, and the one nothing was measuring. Zero
        means the stream is in order; a large value means delivery is blocked
        behind something missing.
        """
        nxt = self.reassembler._next_seq
        if nxt is None or self._gap_high_water < nxt:
            return 0
        return self._gap_high_water - nxt

    def _roam_link(self, path_id: int, addr: tuple[str, int]) -> None:
        """Point a link's reply target at the source of its latest frame.

        Only mutates on an actual change, so a stable connection costs nothing.
        The LinkEndpoint is frozen for its identity fields but remote is
        reassigned wholesale via dataclasses.replace to keep it hashable-safe.
        """
        link = self._links.get(path_id)
        if link is None:
            if not self._roam:
                return
            # The home listener is physically path 0, but each sender path
            # gets an independent logical endpoint and return address.
            template = self._links.get(0)
            if template is None:
                return
            link = replace(template, path_id=path_id, remote=addr)
            self._links[path_id] = link
            with self._adaptive_lock:
                self.scheduler.add_path(PathState(path_id, link.name, weight=link.weight))
            log.debug("link %s roamed to %s", link.name, addr)
            return
        if link.remote == addr:
            return
        self._links[path_id] = replace(link, remote=addr)
        with self._adaptive_lock:
            self._ka_sent.pop(path_id, None)
            self._link_reply_id.pop(path_id, None)
            self._clear_adaptive_evidence(path_id)
        log.debug("link %s roamed to %s", link.name, addr)

    def _deliver_to_wireguard(self, payloads: list[bytes]) -> None:
        if not self._wg_peer:
            return
        for payload in payloads:
            try:
                self._local.sendto(payload, self._wg_peer)
                client_bytes = _wireguard_client_bytes_estimate(payload)
                if client_bytes is not None:
                    self.stats.client_payload_rx_bytes += client_bytes
                    self._last_client_payload_at = self._clock()
            except OSError as exc:
                self.stats.local_send_errors += 1
                log.debug("local delivery failed: %s", exc)

    def client_idle_for_s(self) -> float:
        """Seconds since real client data was observed in either direction."""
        return max(0.0, self._clock() - self._last_client_payload_at)

    # ---- the loop --------------------------------------------------------

    def _tick_home_downstream(self) -> None:
        if self._clock() - self._last_home_probe_at >= HOME_PROBE_INTERVAL_S:
            self.send_keepalives()
            self._last_home_probe_at = self._clock()
        for path_id in list(self._links):
            age = self.link_rx_age_s(path_id)
            if (
                path_id != 0
                and path_id not in self._socks
                and age is not None
                and age >= HOME_LINK_PRUNE_S
            ):
                self.remove_link(path_id)
                self.forget_link(path_id)
                continue
            if not self._heard_recently(path_id) or self._home_probe_overdue(path_id):
                self.set_link_health(path_id, False)

    def tick(self) -> None:
        """Time-driven work: release stalled reorder gaps, send due NACKs."""
        if self._home_downstream:
            self._tick_home_downstream()
        now = self._clock()
        if now - self._quickest_judged_at >= QUICKEST_JUDGE_S:
            self._quickest_judged_at = now
            self._choose_quickest()
        if now - self._last_duplicate_loss_sample >= 2.0:
            self._last_duplicate_loss_sample = now
            with self._adaptive_lock:
                losses = {
                    path.path_id: self._adaptive_loss_pct(path.path_id, now)
                    for path in self.scheduler.healthy_paths
                }
                self.scheduler.update_duplicate_loss(losses, self._adaptive_duplicate_loss_pct)
        self.reassembler.deliver_at_once = self._deliver_at_once()
        self._deliver_to_wireguard(self.reassembler.tick())
        due = self.nacks.due()
        if due:
            healthy_paths = self._healthy_path_ids()
            for seq in due:
                self._send_nack(seq, healthy_paths)
        self._maybe_adapt_recovery(now)

    def _deliver_at_once(self) -> bool:
        """Whether the reassembler hands packets up across a gap: the setting
        is on and exactly one leg carries, so there is no slower leg a missing
        packet could still be on (#648)."""
        return self._deliver_at_once_on_one_leg and len(self.scheduler.carrying_paths) == 1

    def _choose_quickest(self) -> None:
        """Judge the carrying legs again and tell the scheduler."""
        with self._adaptive_lock:
            legs = [
                LegReading(
                    p.path_id,
                    rtt,
                    self._link_rx[p.path_id],
                    self.link_loss_pct(p.path_id),
                    self._usual_gap_s(p.path_id),
                )
                for p in self.scheduler.carrying_paths
                if (rtt := self._smooth_rtt.get(p.path_id)) is not None
                and p.path_id in self._link_rx
            ]
            self.scheduler.set_quickest(quickest_leg(self.scheduler.quickest, legs))

    def _adaptive_loss_pct(self, path_id: int, now: float) -> float | None:
        """Use enough recent probe outcomes from the current link episode.

        Payload traffic cannot refresh this evidence, and re-adoption must not
        inherit a previous episode's loss window. Keep at most two minutes of
        probes and require a recent outcome as well as sufficient resolution.
        """
        with self._adaptive_lock:
            threshold = self._adaptive_duplicate_loss_pct
            if not 5.0 <= threshold < 100.0:
                return None
            outcomes = self._adaptive_ka.get(path_id)
            if not outcomes or now - outcomes[-1][0] >= PEER_SILENT_S:
                return None
            recent = [lost for observed, lost in outcomes if now - observed <= 120.0]
            if not recent or 100.0 / len(recent) > threshold / 2:
                return None
            return 100.0 * sum(recent) / len(recent)

    def _worst_known_rtt_ms(self, now: float | None = None) -> float | None:
        """Max recent RTT among the paths carrying traffic.

        Reuses the SAME recency rule #4's healthy flag does rather than a new
        constant: a leg that has gone silent freezes `_link_rtt` at whatever
        it last read, and an unfiltered max would let one leg's last gasp
        before dying pin a stale, possibly-bad RTT in the adaptive decision
        forever - the deadline would never relax back toward baseline.
        """
        if not self._link_rtt:
            return None
        now = self._clock() if now is None else now
        worst = None
        link_rx = self._link_rx
        for path_id in self._carrying_path_ids():
            rtt = self._link_rtt.get(path_id)
            last = link_rx.get(path_id)
            if rtt is None or last is None or (now - last) >= PEER_SILENT_S:
                continue
            if worst is None or rtt > worst:
                worst = rtt
        return worst

    def _maybe_adapt_recovery(self, now: float | None = None) -> None:
        now = self._clock() if now is None else now
        eval_due = self._adaptive.eval_due(now)
        if not self._peer_rtt_dirty and not eval_due:
            return
        self._peer_rtt_dirty = False
        carrying = set(self._carrying_path_ids())
        peer_rtts = [
            rtt
            for pid, (rtt, seen) in self._peer_rtt.items()
            if pid in carrying and now - seen < PEER_SILENT_S
        ]
        peer_skew_ms = max(peer_rtts) - min(peer_rtts) if len(peer_rtts) >= 2 else None
        worst_rtt_ms = self._worst_known_rtt_ms(now) if eval_due else None
        changed = self._adaptive.maybe_adapt(
            late_total=self.reassembler.stats.too_late_dropped,
            worst_rtt_ms=worst_rtt_ms,
            peer_skew_ms=peer_skew_ms,
            now=now,
        )
        if not changed:
            return
        self.reassembler.reorder_deadline_s = self._adaptive.deadline_ms / 1000.0
        self.retransmit.set_hold_ms(self._adaptive.hold_ms())
        self.nacks.set_max_delay_ms(self._adaptive.nack_max_delay_ms())
        log.info(
            "adaptive recovery: reorder deadline now %dms (hold %dms, nack ceiling %dms)",
            self._adaptive.deadline_ms,
            self._adaptive.hold_ms(),
            self._adaptive.nack_max_delay_ms(),
        )

    def run_once(self, timeout: float = 0.05) -> None:
        events = self._sel.select(0 if self._waiting else timeout)
        # Start the clock AFTER select. Including the wait would mean an idle
        # transport reported ~50000us of "loop time" and a busy one reported
        # less, which is backwards and exactly the reading that briefly fooled
        # me. This measures work done, not time spent waiting for work.
        _t0 = self._clock()
        for key, _mask in events:
            kind, path_id = key.data
            if kind == "local" and self._first is not None:
                self._fetch_local()
                continue
            recvfrom = key.fileobj.recvfrom
            for _ in range(RECV_BATCH):
                try:
                    raw, addr = recvfrom(_RECV_MAX)
                except OSError:
                    # BlockingIOError is the ordinary exit: the socket is
                    # drained. Any other OSError means this socket is not
                    # usable this pass, and the answer is the same either way -
                    # move on to the next one and let the loop keep running.
                    break
                if kind == "local":
                    # Remember where WireGuard is talking from, so decapsulated
                    # packets can be handed back to it.
                    self._wg_peer = addr
                    self.send_payload(raw)
                else:
                    # The source address is HANDED DOWN rather than acted on
                    # here. Roaming used to happen at this line, before the
                    # datagram had been parsed or judged, which made one
                    # unauthenticated 17-byte header enough to point every
                    # reply at a stranger. _on_link_data roams only after the
                    # frame has passed the epoch gate (and, above the off rung,
                    # its MAC).
                    self._deliver_to_wireguard(self._on_link_data(raw, path_id, addr))
        self._send_waiting()
        self.tick()
        # Rolling mean, cheap and good enough to spot a datapath regression.
        # Weighted so a single slow iteration does not dominate but a sustained
        # change moves it within a few seconds.
        # Only sample iterations that actually handled traffic; an idle wake-up
        # costs nothing and would drag the mean toward zero, hiding a regression.
        if events:
            _us = (self._clock() - _t0) * 1e6
            self._loop_us = _us if self._loop_us == 0.0 else self._loop_us * 0.99 + _us * 0.01

    def run(self) -> None:
        self._running = True
        log.info("transport running on %s", self._local.getsockname())
        while self._running:
            try:
                self.run_once()
            except Exception:
                # The loop outliving a bug is the point: a crash here strands
                # the vehicle. Log with a traceback and keep moving.
                log.exception("transport loop error; continuing")

    def stop(self) -> None:
        self._running = False

    def close(self) -> None:
        self.stop()
        for path_id in list(self._socks):
            self.remove_link(path_id)
        try:
            self._sel.unregister(self._local)
        except (KeyError, ValueError):
            pass
        self._local.close()
        self._sel.close()

    def stats_dict(self) -> dict[str, object]:
        client_payload_bytes = (
            self.stats.client_payload_tx_bytes + self.stats.client_payload_rx_bytes
        )
        out: dict[str, object] = {
            "transport": {
                **self.stats.as_dict(),
                "leg_receive_drops": self._closed_leg_drops
                + sum(receive_drops(sock) for sock in list(self._socks.values())),
                "local_receive_drops": receive_drops(self._local),
            },
            "reassembly": self.reassembler.stats.as_dict(),
            "retransmit": self.retransmit.stats.as_dict(),
            "nacks": self.nacks.stats.as_dict(),
            # reorder_deadline_ms here is the LIVE value adaptive recovery is
            # currently running (#62), not the configured baseline - it moves
            # within [baseline, max_deadline_ms] and stats_dict is the way to
            # see that from outside the process without a code change.
            "recovery": self._adaptive.stats.as_dict(),
            "classifier": self.classifier.stats(),
            "links": len(self._links),
            # A leg counts only while the peer is still reaching us on it.
            # The scheduler's flag drops on a send error alone, and a peer
            # that vanishes causes none - this read 1 for the whole 7 h the
            # router was gone on 2026-09-04 (#4, PEER_SILENT_S).
            "healthy": sum(
                1 for path_id in self._healthy_path_ids() if self._heard_recently(path_id)
            ),
            "peer_silent_s": round(self.peer_silent_s(), 1),
            "client_payload_bytes": client_payload_bytes,
            "client_idle_s": round(self.client_idle_for_s(), 1),
            # The three that would have caught #2169 without an SSH session.
            # gap_depth is the driver; buffered is how much is stuck behind it;
            # loop_us is what the two of them cost per iteration.
            "gap_depth": self.gap_depth(),
            "buffered": len(self.reassembler._buffer),
            "loop_us": round(self._loop_us, 1),
        }
        # The auth section appears ONLY above the off rung, so a deployment
        # that has not started the rollout reports exactly the keys it always
        # did and no dashboard or log parser sees a new field it must handle.
        # `legacy` falling to zero at both ends is the evidence that moving to
        # `require` is safe; `key` is what proves the two ends hold the same
        # key material when it does not.
        if self._auth is not AuthLevel.OFF:
            out["auth"] = {
                "level": str(self._auth),
                "key": self._identity.key_id() if self._identity else "",
                "verified": self.stats.mac_verified,
                "legacy": self.stats.mac_legacy,
                "rejected": self.stats.mac_rejected,
            }
        return out
