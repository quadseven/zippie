"""Keep a relay phone's Wi-Fi awake while its leg is in use (#699).

A phone's Wi-Fi radio sleeps between packets, and the access point holds what
arrives until it next listens. Measured 2026-12-22 from the travel router to two
relay phones with a strong signal: echo packets were answered in 3 to 5 ms or in
100 to 900 ms, with little between. At one packet a second 9 to 72% of answers
took over 100 ms, at one every 50 ms 0 to 6%. So the router makes sure a phone
it is using hears something about every 50 ms.

WHY AN ECHO REQUEST AND NOT A BOND FRAME. A relay forwards every datagram that
arrives on its port to home over cellular, without looking inside, so there is
no frame it ignores: a keepalive every 50 ms would spend mobile data. A datagram
from a second router socket is worse, because the Android relay moves its return
path to the newest source port of the router's address. An echo request is
answered by the phone's own network stack and never reaches the relay app, so it
works on every build in the field and cannot touch cellular.

WHY ITS OWN THREAD AND NOT THE TRANSPORT'S LOOP. transport.py is shipped to the
home end byte for byte, so a change there restarts the far end of the bond. This
needs nothing from the transport that it does not already publish: per-leg byte
totals say whether anything was sent, and the receive age says whether the phone
is there. Nothing is written back, so round-trip, loss, usage and eviction
readings cannot see these packets.

THE ANSWERS ARE DISCARDED, in the kernel. The request is what wakes the radio.
"""

from __future__ import annotations

import logging
import os
import socket
import struct
import threading
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from typing import Any

from zippie.models import PolicyConfig

log = logging.getLogger("zippie.relay_wake")

# Below 20 ms the thread's own wakeups cost more than the packets buy, and past
# a second a phone sleeps between any two packets, so a longer interval is a
# spend with no effect.
WAKE_INTERVAL_MS_MIN = 20
WAKE_INTERVAL_MS_MAX = 1000
# A cut-off under one sample window would switch off between two samples of
# steady traffic. Over ten minutes is "never" to a phone's battery.
WAKE_IDLE_S_MIN = 10.0
WAKE_IDLE_S_MAX = 600.0

# How often client traffic is sampled, and how long the thread sleeps when there
# is nobody to wake.
SAMPLE_INTERVAL_S = 0.5
# Traffic is judged over this long, so a slow steady session adds up.
ACTIVITY_WINDOW_S = 10.0
# A phone nothing has come back from for this long is not in use, whatever the
# link table says.
RELAY_HEARD_S = 30.0
# After a failed send or a fault, so a missing bridge is not retried 20 times a
# second.
RETRY_AFTER_S = 5.0

_ICMP_ECHO_REQUEST = 8
_SOL_RAW = 255  # linux/socket.h; the socket module does not export it
_ICMP_FILTER = 1  # linux/icmp.h; a set bit drops that ICMP type
_ICMP_DROP_ALL = struct.pack("=I", 0xFFFFFFFF)


@dataclass(frozen=True)
class WakeLeg:
    """One relay phone: which transport link it is, and where to knock."""

    path_id: int
    name: str
    host: str
    device: str


@dataclass
class _LegState:
    tx_bytes: int
    checked_at: float
    # The earliest moment the last packet to this phone can have left.
    last_sent_at: float
    failing: bool = False
    retry_at: float = float("-inf")


def wake_settings(policy: PolicyConfig) -> tuple[float, float] | None:
    """(interval, idle cut-off) in seconds, clamped; None when switched off.

    Zero or below in EITHER field is the off switch. Anything else out of range
    is pulled to the nearest bound.
    """
    interval_ms, idle_s = policy.relay_wake_interval_ms, policy.relay_wake_idle_after_s
    # `not >` rather than `<=`, so a NaN from the config file reads as off.
    if interval_ms <= 0 or not idle_s > 0:
        return None
    interval_ms = max(WAKE_INTERVAL_MS_MIN, min(interval_ms, WAKE_INTERVAL_MS_MAX))
    return interval_ms / 1000.0, max(WAKE_IDLE_S_MIN, min(idle_s, WAKE_IDLE_S_MAX))


def echo_request(ident: int, seq: int) -> bytes:
    """An ICMP echo request with no payload: 8 bytes, 28 with its IP header."""
    total = (_ICMP_ECHO_REQUEST << 8) + ident + seq
    total = (total & 0xFFFF) + (total >> 16)
    total = (total & 0xFFFF) + (total >> 16)
    return struct.pack("!BBHHH", _ICMP_ECHO_REQUEST, 0, ~total & 0xFFFF, ident, seq)


def open_echo_socket(device: str) -> socket.socket:
    """A send-only raw ICMP socket pinned to one interface.

    A raw ICMP socket is handed a copy of every ICMP packet the router receives.
    Nothing here reads them, so the filter drops them all before they are queued.
    """
    sock = socket.socket(socket.AF_INET, socket.SOCK_RAW, socket.IPPROTO_ICMP)
    try:
        sock.setblocking(False)
        sock.setsockopt(_SOL_RAW, _ICMP_FILTER, _ICMP_DROP_ALL)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_BINDTODEVICE, device.encode() + b"\0")
    except BaseException:
        sock.close()
        raise
    return sock


class ClientActivity:
    """When the bond last carried client traffic, not counting its own check.

    `client_idle_for_s` cannot answer this. The agent's delivery check pings
    through the tunnel every 5 s, and the transport counts those encrypted pings
    as client data because it cannot tell them apart, so that clock never passes
    5 s. This one compares byte totals and takes off what the check can account
    for, plus one round that may still be in flight.
    """

    def __init__(self, check_round_bytes: int) -> None:
        self._round_bytes = check_round_bytes
        self._base: tuple[float, int, int] | None = None
        self._last_active: float | None = None

    def sample(self, now: float, client_bytes: int, check_rounds: int) -> None:
        if self._base is None:
            self._base = (now, client_bytes, check_rounds)
            return
        since, base_bytes, base_rounds = self._base
        own = (check_rounds - base_rounds + 1) * self._round_bytes
        if client_bytes - base_bytes > own:
            self._last_active = now
        elif now - since < ACTIVITY_WINDOW_S:
            return
        self._base = (now, client_bytes, check_rounds)

    def idle_for_s(self, now: float) -> float:
        """Seconds since client traffic was last seen; infinite before any."""
        return float("inf") if self._last_active is None else now - self._last_active


class RelayWaker:
    """Sends the packets. `step` is one pass; `run` is the thread around it.

    `datapath` is the agent's DatapathPort and is only ever read.
    """

    def __init__(
        self,
        datapath: Any,
        *,
        interval_s: float,
        idle_after_s: float,
        check_rounds: Callable[[], int],
        check_round_bytes: int,
        open_socket: Callable[[str], Any] = open_echo_socket,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._datapath = datapath
        self._interval_s = interval_s
        self._idle_after_s = idle_after_s
        self._check_rounds = check_rounds
        self._open_socket = open_socket
        self._clock = clock
        self._activity = ClientActivity(check_round_bytes)
        self._next_sample_at = float("-inf")
        self._ident = os.getpid() & 0xFFFF
        self._seq = 0
        self._legs: tuple[WakeLeg, ...] = ()
        self._states: dict[WakeLeg, _LegState] = {}
        self._socks: dict[str, Any] = {}
        self._stop = threading.Event()

    def set_legs(self, legs: Iterable[WakeLeg]) -> None:
        """Replace the phones worth waking. Called by the control loop; the
        thread reads the tuple once per pass, so a swap needs no lock."""
        self._legs = tuple(legs)

    def step(self) -> float:
        """Send what is due and return how long to wait before the next pass.

        The transport publishes how much it has sent on a leg, not when, so a
        packet seen on this pass is dated to the previous one: the gap can come
        out short, never long. At 100 ms one of the measured phones was asleep
        again. A quiet leg is looked at once per interval, which is also when it
        is due. A leg with traffic of its own is looked at twice as often, because
        dating that traffic a whole interval back would always read as due.
        """
        now = self._clock()
        if now >= self._next_sample_at:
            client_bytes = self._datapath.stats_dict()["client_payload_bytes"]
            self._activity.sample(now, client_bytes, self._check_rounds())
            self._next_sample_at = now + SAMPLE_INTERVAL_S
        legs = self._legs if self._activity.idle_for_s(now) < self._idle_after_s else ()
        awake = [leg for leg in legs if self._heard(leg)]
        self._forget_all_but(awake)
        if not awake:
            return SAMPLE_INTERVAL_S
        sent = self._datapath.link_bytes()
        # A list, not a generator: any() must not stop at the first busy leg.
        busy = any([self._visit(leg, sent.get(leg.path_id, (0, 0))[0], now) for leg in awake])
        return self._interval_s / 2 if busy else self._interval_s

    def _heard(self, leg: WakeLeg) -> bool:
        age = self._datapath.link_rx_age_s(leg.path_id)
        return age is not None and age < RELAY_HEARD_S

    def _forget_all_but(self, awake: list[WakeLeg]) -> None:
        for leg in [leg for leg in self._states if leg not in awake]:
            del self._states[leg]
            log.info("relay %s: no longer keeping its wifi awake", leg.name)

    def _visit(self, leg: WakeLeg, tx_bytes: int, now: float) -> bool:
        """Send if due. True when the leg has traffic of its own to look out for."""
        state = self._states.get(leg)
        had_traffic = False
        if state is None:
            log.info("relay %s: keeping its wifi awake while the bond is in use", leg.name)
            state = _LegState(tx_bytes, now, float("-inf"))
            self._states[leg] = state
        elif tx_bytes != state.tx_bytes:
            had_traffic = True
            state.tx_bytes = tx_bytes
            state.last_sent_at = state.checked_at
        state.checked_at = now
        # A quarter interval of tolerance, so a pass that woke a hair early sends
        # now and not a whole pass late.
        due_at = state.last_sent_at + self._interval_s * 0.75
        if now < due_at:
            return True
        if now >= state.retry_at:
            self._send(leg, state, now)
        return had_traffic

    def _send(self, leg: WakeLeg, state: _LegState, now: float) -> None:
        self._seq = (self._seq + 1) & 0xFFFF
        try:
            sock = self._socks.get(leg.device)
            if sock is None:
                sock = self._socks[leg.device] = self._open_socket(leg.device)
            sock.sendto(echo_request(self._ident, self._seq), (leg.host, 0))
        except OSError as exc:
            # The bond does not depend on this packet, so the leg carries on
            # with a sleepy phone. Said once per run of failures.
            if not state.failing:
                log.warning("relay %s: cannot keep its wifi awake: %s", leg.name, exc)
            state.failing = True
            state.retry_at = now + RETRY_AFTER_S
            # The bridge may have been rebuilt; a socket pinned to the old one
            # never works again.
            self._close_socket(leg.device)
            return
        state.failing = False
        state.last_sent_at = now

    def _close_socket(self, device: str) -> None:
        sock = self._socks.pop(device, None)
        if sock is not None:
            sock.close()

    def run(self) -> None:
        try:
            while not self._stop.is_set():
                try:
                    wait_s = self.step()
                except Exception:
                    # An extra must not take the agent down, and must not go
                    # quiet for the rest of a drive over one bad pass either.
                    log.exception("relay wake pass failed; trying again")
                    wait_s = RETRY_AFTER_S
                self._stop.wait(wait_s)
        finally:
            for device in list(self._socks):
                self._close_socket(device)

    def stop(self) -> None:
        self._stop.set()
