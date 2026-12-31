"""Puts the upload hold of `upload_hold.py` on the bond, and takes it off again.

IT MUST NEVER GET STUCK. Four things take the queue away, and none needs another:
this loop at every doubt, the agent when it starts and stops, the router's watchdog
when `BEAT` is old, and the ways back of an install. `BEAT` holds the router's uptime,
not the clock, which jumps after a start; it is written only after a pass in which tc
showed what this loop wants.
"""

from __future__ import annotations

import contextlib
import logging
import os
import re
import select
import socket
import struct
import threading
import time
from collections import deque
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from . import net
from .upload_hold import Ping, Reading, UploadHold

log = logging.getLogger(__name__)

# Never 7:, which is the number of the ten minute trial (scripts/upload-cap-trial.sh).
# travel/gl-mt3000/upload-hold-clear.sh knows the same number and the same file.
HANDLE = "7a:"
BEAT = Path("/tmp/zippie-upload-hold.beat")
PASS_S = 0.2
CHECK_S = 1.0
# How often somebody else's queue is looked at again.
FOREIGN_CHECK_S = 30.0
TC_TIMEOUT_S = 2.0
RATE_OVER_S = 1.0
FACTS_OLD_S = 10.0
FAULT_PAUSE_S = 5.0
# Below this upload nothing can be held, so the hotspot, often a phone, is asked
# once a second and not five times.
IDLE_KBIT = 500.0
IDLE_PASS_S = 1.0
_ROOT = re.compile(r"^qdisc (\S+) (\S+) root\b", re.MULTILINE)


@dataclass(frozen=True)
class Leg:
    """A carrying leg as the control loop saw it. `gateway` is empty when it has none."""

    ifname: str
    gateway: str
    hotspot: str
    tx_bps: float


class TcQueue:
    """htb with fq_codel at the root of `dev`, as the trial's bench has proven it."""

    def __init__(self, dev: str) -> None:
        self.dev = dev

    def _tc(self, *args: str) -> str:
        return net.run(["tc", *args], timeout=TC_TIMEOUT_S).stdout or ""

    def root(self) -> str | None:
        """`"free"`, `"ours"`, `"other"`, or `None` when the interface is not there."""
        if not Path(f"/sys/class/net/{self.dev}").exists():
            return None
        found = _ROOT.search(self._tc("qdisc", "show", "dev", self.dev))
        if found is None:
            raise net.NetError("tc shows no root queue")
        kind, handle = found.groups()
        if handle == HANDLE:
            return "ours"
        return "free" if kind == "noqueue" else "other"

    @staticmethod
    def _rate(kbit: float) -> list[str]:
        # The burst must hold what one timer tick sends, or the rate is not reached.
        burst = max(15_000, round(kbit * 1000 / 8 / 100))
        return ["htb", "rate", f"{kbit:.0f}kbit", "burst", str(burst)]

    def put(self, kbit: float) -> None:
        try:
            self._tc(
                "qdisc", "add", "dev", self.dev, "root", "handle", HANDLE, "htb", "default", "1"
            )
            self._tc(
                "class", "add", "dev", self.dev, "parent", HANDLE, "classid", f"{HANDLE}1",
                *self._rate(kbit),
            )  # fmt: skip
            self._tc("qdisc", "add", "dev", self.dev, "parent", f"{HANDLE}1", "fq_codel", "noecn")
        except net.NetError:
            with contextlib.suppress(net.NetError):
                self.clear()
            raise

    def change(self, kbit: float) -> None:
        self._tc(
            "class", "change", "dev", self.dev, "parent", HANDLE, "classid", f"{HANDLE}1",
            *self._rate(kbit),
        )  # fmt: skip

    def clear(self) -> None:
        """Take our queue away. Anybody else's stays."""
        if self.root() == "ours":
            self._tc("qdisc", "del", "dev", self.dev, "root", "handle", HANDLE)


class Pinger:
    """Small pings out of one interface, without a process for each."""

    def __init__(self, ifname: str, gateway: str) -> None:
        self.gateway = gateway
        self.sent: deque[Ping] = deque(maxlen=60)
        self._next = 0
        self._ident = os.getpid() & 0xFFFF
        self._sock = socket.socket(socket.AF_INET, socket.SOCK_RAW, socket.IPPROTO_ICMP)
        try:
            self._sock.setsockopt(socket.SOL_SOCKET, socket.SO_BINDTODEVICE, ifname.encode())
            self._sock.setblocking(False)
        except OSError:
            self._sock.close()
            raise

    @staticmethod
    def packet(ident: int, seq: int) -> bytes:
        head = struct.pack("!BBHHH", 8, 0, 0, ident, seq)
        total = sum(struct.unpack("!4H", head))
        total = (total & 0xFFFF) + (total >> 16)
        return head[:2] + struct.pack("!H", ~total & 0xFFFF) + head[4:]

    def send(self, now: float) -> None:
        seq = self._next & 0xFFFF
        self._next += 1
        self.sent.append(Ping(now, None))
        # A full or missing link is a ping without an answer, not a fault.
        with contextlib.suppress(OSError):
            self._sock.sendto(self.packet(self._ident, seq), (self.gateway, 0))

    def take(self, data: bytes, source: str, now: float) -> None:
        start = (data[0] & 0x0F) * 4 if data else 0
        if source != self.gateway or len(data) < start + 8:
            return
        kind, _, _, ident, seq = struct.unpack("!BBHHH", data[start : start + 8])
        at = (seq - (self._next - len(self.sent))) & 0xFFFF
        if kind != 0 or ident != self._ident or at >= len(self.sent):
            return
        ping = self.sent[at]
        if ping.answer_ms is None:
            self.sent[at] = Ping(ping.sent_at, (now - ping.sent_at) * 1000.0)

    def wait(self, until: float, clock: Callable[[], float]) -> None:
        while True:
            left = until - clock()
            if left <= 0 or not select.select([self._sock], [], [], left)[0]:
                return
            with contextlib.suppress(OSError):
                data, source = self._sock.recvfrom(256)
                self.take(data, source[0], clock())

    def close(self) -> None:
        self._sock.close()


class UploadQueue:
    """The loop: ping, ask `UploadHold`, make tc agree, write the beat."""

    def __init__(
        self,
        dev: str,
        *,
        queue: TcQueue | None = None,
        pinger: Callable[[str, str], Pinger] = Pinger,
        clock: Callable[[], float] = time.monotonic,
        beat: Path = BEAT,
    ) -> None:
        self.dev, self.beat = dev, beat
        self.queue = queue or TcQueue(dev)
        self.hold = UploadHold()
        self.holds, self.held_s = 0, 0.0
        self._new_pinger, self._clock = pinger, clock
        self._facts: tuple[float, tuple[Leg, ...]] = (float("-inf"), ())
        self._pinger: Pinger | None = None
        self._watched: tuple[str, str, str] | None = None
        self._bytes: deque[tuple[float, int, int]] = deque()
        self._applied: float | None = None
        self._put_at = 0.0
        self._checked_at = float("-inf")
        self._foreign = False
        # Whether tc is known to show no queue of ours that this loop forgot. Not at
        # the start, and not after a fault. Until then: no beat, no hold.
        self._sure = False
        self._upload_kbit = 0.0
        self._fault: str | None = None
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def tell(self, legs: list[Leg]) -> None:
        """What the control loop sees; called on each of its passes."""
        self._facts = (self._clock(), tuple(legs))

    def status(self) -> dict[str, object]:
        hold, held = self.hold, self._applied
        since = self._clock() - self._put_at if held is not None else 0.0
        return {
            "limit_kbit": None if held is None else round(held),
            "delay_ms": None if hold.delay_ms is None else round(hold.delay_ms, 1),
            "rest_ms": None if hold.rest_ms is None else round(hold.rest_ms, 1),
            "holds": self.holds,
            "held_s": round(self.held_s + since),
            "why": hold.why,
            "fault": self._fault,
        }

    def start(self) -> None:
        if self._thread is None:
            self._thread = threading.Thread(target=self._run, name="upload-queue", daemon=True)
            self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=3 * TC_TIMEOUT_S)
        self.clear_leftover()

    def clear_leftover(self) -> None:
        """Also for an agent that has this switched off: a former one may have held."""
        try:
            self.queue.clear()
            self.beat.unlink(missing_ok=True)
        except (net.NetError, OSError) as exc:
            log.warning("could not take the upload hold off %s: %s", self.dev, exc)

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                self.one_pass()
                self._works()
            except Exception as exc:  # noqa: BLE001  whatever failed: nothing is held, and go on
                self._give_up(exc)
                self._stop.wait(FAULT_PAUSE_S)
        self._close_pinger()

    def _works(self) -> None:
        if self._fault is not None:
            log.info("the upload hold works again")
            self._fault = None

    def _give_up(self, exc: Exception) -> None:
        fault = f"{type(exc).__name__}: {exc}"
        if fault != self._fault:
            log.warning("no upload hold: %s", fault)
        self._fault = fault
        self.hold.lost()
        self._note_end()
        self._close_pinger()
        self._bytes.clear()
        # Now, and if that fails at the start of each pass; no beat before it is gone.
        self._sure = False
        with contextlib.suppress(net.NetError, OSError):
            self._make_sure()

    def _close_pinger(self) -> None:
        if self._pinger is not None:
            self._pinger.close()
        self._pinger, self._watched = None, None

    def _leg(self, now: float) -> tuple[Leg | None, float]:
        """The leg with the most upload, and its share of all."""
        at, legs = self._facts
        if now - at > FACTS_OLD_S or not legs:
            return None, 0.0
        most = max(legs, key=lambda leg: leg.tx_bps)
        total = sum(leg.tx_bps for leg in legs)
        if len(legs) == 1:
            return most, 1.0
        return most, most.tx_bps / total if total > 0 else 0.0

    def _rates(self, now: float) -> tuple[float, float]:
        base = Path(f"/sys/class/net/{self.dev}/statistics")
        up = int((base / "tx_bytes").read_text())
        down = int((base / "rx_bytes").read_text())
        if self._bytes and up < self._bytes[-1][1]:
            self._bytes.clear()  # the interface is a new one
        self._bytes.append((now, up, down))
        while len(self._bytes) > 2 and now - self._bytes[1][0] >= RATE_OVER_S:
            self._bytes.popleft()
        first_at, first_up, first_down = self._bytes[0]
        if now - first_at < RATE_OVER_S / 2:
            return 0.0, 0.0
        per = 8 / 1000 / (now - first_at)
        return (up - first_up) * per, (down - first_down) * per

    def _make_sure(self) -> None:
        self.queue.clear()
        if self.queue.root() == "ours":
            raise net.NetError("tc did not take the upload hold away")
        self._sure = True

    def one_pass(self) -> None:
        if not self._sure:
            self._make_sure()
        now = self._clock()
        leg, share = self._leg(now)
        if leg is not None and not leg.gateway:
            leg = None  # a phone on the LAN: there is no first hop of ours to watch
        watched = None if leg is None else (leg.ifname, leg.gateway, leg.hotspot)
        if watched != self._watched:
            self._close_pinger()
            if leg is not None:
                self._pinger = self._new_pinger(leg.ifname, leg.gateway)
            self._watched = watched
        idle = self._applied is None and self._upload_kbit < IDLE_KBIT
        pause = IDLE_PASS_S if idle else PASS_S
        if self._pinger is None:
            self._stop.wait(pause)
        else:
            self._pinger.send(now)
            self._pinger.wait(now + pause, self._clock)
        now = self._clock()

        # tc is asked before a start and once a second while held, not in every pass:
        # each question is a process on a small router.
        every = CHECK_S if self._applied is not None else FOREIGN_CHECK_S if self._foreign else None
        if every is not None and now - self._checked_at >= every:
            self._look(now)
        up, down = self._rates(now) if Path(f"/sys/class/net/{self.dev}").exists() else (0.0, 0.0)
        self._upload_kbit = up
        pings = () if self._pinger is None else tuple(self._pinger.sent)
        limit = self.hold.step(
            Reading(now, watched and "|".join(watched), pings, up, down, share, self._foreign)
        )
        if limit != self._applied:
            self._make(limit, now)
        self.beat.write_text(f"{Path('/proc/uptime').read_text().split('.')[0]}\n")

    def _look(self, now: float) -> None:
        self._checked_at = now
        root = self.queue.root()
        self._foreign = root == "other"
        if self._applied is not None and root != "ours":
            self.hold.lost()
            self._note_end()

    def _make(self, limit: float | None, now: float) -> None:
        if limit is None:
            self.queue.clear()
            self._note_end()
            return
        if self._applied is not None:
            self.queue.change(limit)
        else:
            root = self.queue.root()
            if root != "free":
                # Not ours to touch. The next passes stay away while it is there.
                self.hold.lost()
                self._foreign = root == "other"
                self._checked_at = now
                if root == "ours":
                    self.queue.clear()
                return
            self.queue.put(limit)
            self.holds += 1
            self._put_at = now
            log.info(
                "upload held at %.0f kbit: first hop %.0f ms, %.0f at rest",
                limit,
                self.hold.delay_ms or 0.0,
                self.hold.rest_ms or 0.0,
            )
        self._applied = limit

    def _note_end(self) -> None:
        if self._applied is None:
            return
        lasted = self._clock() - self._put_at
        self.held_s += lasted
        self._applied = None
        log.info("upload free again after %.0f s: %s", lasted, self.hold.why)
