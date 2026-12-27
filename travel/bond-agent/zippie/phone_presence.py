"""Known phones that are on the LAN with their relay port closed (#691).

A phone whose relay has stopped goes quiet, and quiet looks the same as a phone
that left. The router can tell the two apart without the phone's help, so this
covers app builds that say nothing when they stop.

TWO FACTS, BOTH THE ROUTER'S OWN. The neighbour table says which address the
phone has now, matched by the hardware address it had while it was a leg. A
datagram to its relay port then comes back refused only if the phone is there
and nothing is listening. No answer proves nothing: the phone may have left, be
asleep, or be running a relay that ignores strangers. Then nothing is reported.

WORDS ONLY. Nothing here makes a leg, a lease or a route. The hardware address
is used for matching and is never logged or published.

NOT PERSISTED, like the leases in dynamic.py. After the agent restarts, a phone
is known again once it has announced.
"""

from __future__ import annotations

import logging
import socket
import threading
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass, replace
from pathlib import Path

from zippie.dynamic import RELAY_BRIDGE, DynamicLeg

log = logging.getLogger("zippie.presence")

CHECK_INTERVAL_S = 30.0
# A finding is not repeated once this many seconds pass without a check, so a
# checker that died cannot leave a phone described forever.
FRESH_S = 3 * CHECK_INTERVAL_S
MAX_KNOWN_PHONES = 64
ARP_TABLE = Path("/proc/net/arp")
_ARP_COMPLETE = 0x2


def read_neighbours(table: Path = ARP_TABLE) -> dict[str, str]:
    """IPv4 address -> hardware address, for resolved entries on the LAN bridge."""
    try:
        lines = table.read_text(encoding="ascii", errors="replace").splitlines()[1:]
    except OSError as exc:
        log.warning("neighbour table unavailable: %s", exc)
        return {}
    result = {}
    for line in lines:
        fields = line.split()
        if len(fields) < 6 or fields[5] != RELAY_BRIDGE:
            continue
        try:
            complete = int(fields[2], 16) & _ARP_COMPLETE
        except ValueError:
            continue
        # Nothing but zeros is a placeholder, not a device.
        if complete and fields[3].strip("0:"):
            result[fields[0]] = fields[3].lower()
    return result


def relay_port_refused(host: str, port: int, timeout_s: float = 0.5) -> bool | None:
    """True only when the phone itself says that nothing listens on the port.
    None when it could not be asked.

    An EMPTY datagram: a relay that is listening forwards what it is sent, and
    this must put nothing on the way to the home end.
    """
    try:
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    except OSError as exc:
        # Nobody was asked, so nothing is known, and the next phone gets its turn.
        log.warning("phone check has no socket: %s", exc)
        return None
    with sock:
        sock.settimeout(timeout_s)
        try:
            sock.connect((host, port))
            sock.send(b"")
            sock.recv(1)
        except ConnectionRefusedError:
            return True
        except OSError:
            # A timeout, or no route. Neither says that the port is closed.
            return False
    return False


@dataclass(frozen=True)
class _Known:
    host: str
    port: int
    hardware: str | None = None
    # Counts the times it came back as a leg, so an answer asked for before it
    # came back is not taken for one about now.
    returns: int = 0


class PhonePresence:
    """Remembers phones that were legs, and checks the ones that are not."""

    def __init__(
        self,
        *,
        neighbours: Callable[[], dict[str, str]] = read_neighbours,
        refused: Callable[[str, int], bool | None] = relay_port_refused,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._neighbours = neighbours
        self._refused = refused
        self._clock = clock
        self._lock = threading.Lock()
        self._known: dict[str, _Known] = {}
        self._live: frozenset[str] = frozenset()
        # name -> (first refused, last refused)
        self._idle: dict[str, tuple[float, float]] = {}
        self._next_check = 0.0
        self._worker: threading.Thread | None = None

    def observe(self, live: Iterable[DynamicLeg], *, by_choice: Iterable[str] = ()) -> None:
        """Take note of the current legs. Never blocks: the control loop calls it.

        `by_choice` names phones that left with reason off_by_choice. A phone
        that left by choice is not a failed path, so it is forgotten here and
        nothing probes it.
        """
        with self._lock:
            names = set()
            for leg in live:
                names.add(leg.name)
                known = self._known.pop(leg.name, None)
                if known is None or (known.host, known.port) != (leg.host, leg.port):
                    known = _Known(leg.host, leg.port)
                elif leg.name not in self._live:
                    known = replace(known, returns=known.returns + 1)
                # The announcement pinned it. The table may name another device
                # at this address while the lease still runs.
                if leg.neighbor and known.hardware != leg.neighbor.lower():
                    known = replace(known, hardware=leg.neighbor.lower())
                # Re-inserted, so the phone seen longest ago is first out.
                self._known[leg.name] = known
                self._idle.pop(leg.name, None)
            for name in by_choice:
                # A live leg wins: a goodbye that arrived and was then renewed
                # is over, and this phone is a leg again.
                if not isinstance(name, str) or name in names:
                    continue
                self._known.pop(name, None)
                self._idle.pop(name, None)
            while len(self._known) > MAX_KNOWN_PHONES:
                dropped = next(iter(self._known))
                del self._known[dropped]
                self._idle.pop(dropped, None)
            self._live = frozenset(names)

    def start_check_if_due(self) -> None:
        """Run a check on its own thread, at most one at a time."""
        with self._lock:
            now = self._clock()
            if not self._known or now < self._next_check:
                return
            if self._worker is not None and self._worker.is_alive():
                return
            self._next_check = now + CHECK_INTERVAL_S
            self._worker = threading.Thread(
                target=self.check, name="zippie-phone-presence", daemon=True
            )
            try:
                self._worker.start()
            except RuntimeError as exc:
                # The control loop called this. A router out of threads must
                # lose this finding and not the tick that holds the bond.
                self._worker = None
                log.warning("phone check not started: %s", exc)

    def check(self) -> None:
        """One pass over the known phones."""
        # The phones first, then the table. The other way round, a phone that got
        # an address meanwhile is matched with the device that had it before.
        with self._lock:
            phones = list(self._known.items())
            live = self._live
        table = self._neighbours()
        address_of = {hardware: host for host, hardware in table.items()}
        for name, phone in phones:
            if name in live:
                self._learn(name, phone, table.get(phone.host))
                continue
            # Without a hardware address, whoever holds the old address now
            # could be another device.
            host = address_of.get(phone.hardware) if phone.hardware else None
            refused = self._refused(host, phone.port) if host is not None else False
            if refused is not None:
                self._record(name, phone, refused)

    def _learn(self, name: str, phone: _Known, hardware: str | None) -> None:
        if hardware is None:
            return
        with self._lock:
            # Not when it left while the table was read: the address may be
            # another device's by then.
            if name in self._live and phone.hardware is None and self._known.get(name) == phone:
                self._known[name] = replace(phone, hardware=hardware)

    def _record(self, name: str, phone: _Known, idle: bool) -> None:
        with self._lock:
            if self._known.get(name) != phone:
                # Asked without the lock, and the phone was a leg again since.
                # That cleared its finding, and this answer is older.
                return
            if not idle or name in self._live:
                if self._idle.pop(name, None):
                    log.info("phone %s no longer refuses its relay port", name)
                return
            now = self._clock()
            first, _last = self._idle.get(name, (now, now))
            if name not in self._idle:
                log.info("phone %s is on the LAN and its relay is not running", name)
            self._idle[name] = (first, now)

    def idle(self) -> dict[str, float]:
        """Phones here with no relay, and for how many seconds that has been so."""
        with self._lock:
            now = self._clock()
            return {
                name: round(max(0.0, now - first), 1)
                for name, (first, last) in sorted(self._idle.items())
                if now - last <= FRESH_S
            }
