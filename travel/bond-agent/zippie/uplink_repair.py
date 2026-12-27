"""Bring back an uplink that keeps its link but has lost its route.

Packet mode only; route mode has RouteTunnels.heal_uplink. A renew alone is not
enough: on the travel router one was acknowledged and the default route stayed
away for eight minutes, until the interface was restarted.

What this cannot repair is a missing link. A Wi-Fi client without its access
point is the router's own software to reconnect, and a restart of the address
layer above it would do nothing.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

from zippie import net
from zippie.store import _atomic_write

log = logging.getLogger("zippie.uplink_repair")

# The first step waits, because most losses mend themselves within seconds.
RENEW_AFTER_S = 15.0
RESTART_AFTER_S = 30.0
# From the first restart to the second; doubled from there up to the ceiling.
RESTART_AGAIN_S = 75.0
RESTART_CEILING_S = 300.0
# From a restart whose `up` failed to the next `up`; doubled up to the same ceiling.
# Short at first, because the repair itself took that interface down.
UP_AGAIN_S = 5.0


class UplinkHost(Protocol):
    def logical_for(self, iface: str) -> str | None: ...
    def status(self, logical: str) -> dict[str, Any] | None: ...
    def renew(self, logical: str) -> None: ...
    def restart(self, logical: str) -> bool: ...
    def up(self, logical: str) -> bool: ...


class NetifdHost:
    logical_for = staticmethod(net.netifd_logical_for)
    status = staticmethod(net.netifd_status)
    renew = staticmethod(net.netifd_renew_logical)
    restart = staticmethod(net.netifd_restart)
    up = staticmethod(net.netifd_up)


@dataclass
class _Uplink:
    iface: str
    # netifd's name for it, learned while it worked: a dead interface is no
    # longer listed under its device, and the leg no longer knows it either.
    logical: str | None
    lost_at: float | None = None
    next_at: float = 0.0
    steps: int = 0
    left_alone: str | None = None
    owed_up: bool = False
    ups: int = 0


class UplinkRepair:
    """Used by one thread at a time. Its commands can take long."""

    def __init__(self, host: UplinkHost | None = None, owed_file: Path | None = None) -> None:
        self.host: UplinkHost = NetifdHost() if host is None else host
        # Which interfaces are down because of a restart, for the next agent. It
        # belongs where a reboot clears it: a boot brings every interface up.
        self.owed_file = owed_file
        self._owed = _read_owed(owed_file)
        self._uplinks = {
            name: _Uplink(iface, logical, lost_at=0.0, owed_up=True)
            for name, (iface, logical) in self._owed.items()
        }

    def _note_owed(self) -> None:
        owed = {
            n: (u.iface, u.logical) for n, u in self._uplinks.items() if u.owed_up and u.logical
        }
        if self.owed_file is None or owed == self._owed:
            return
        try:
            if owed:
                _atomic_write(self.owed_file, json.dumps(owed))
            else:
                self.owed_file.unlink(missing_ok=True)
        except OSError as exc:
            # The restart itself brings the interface up. This is for a cut in between.
            log.warning("cannot note which uplinks are down for a repair: %s", exc)
            return
        self._owed = owed

    def settled(
        self, name: str, iface: str | None, *, has_route: bool, answering: bool, now: float
    ) -> bool:
        """True when `check` would do nothing: all is well, or it is not time yet."""
        uplink = self._uplinks.get(name)
        if iface is not None and has_route:
            return uplink is not None and uplink.iface == iface and uplink.lost_at is None
        if uplink is None or uplink.logical is None:
            return True
        if answering and not uplink.owed_up:
            return uplink.lost_at is None
        return uplink.lost_at is not None and now < uplink.next_at

    def check(
        self, name: str, iface: str | None, *, has_route: bool, answering: bool, now: float
    ) -> None:
        """One look at one leg. Starts no process while the uplink is well."""
        self._look(name, iface, has_route=has_route, answering=answering, now=now)
        self._note_owed()

    def _look(
        self, name: str, iface: str | None, *, has_route: bool, answering: bool, now: float
    ) -> None:
        uplink = self._uplinks.get(name)
        if iface is not None and has_route:
            if uplink is None or uplink.iface != iface:
                self._uplinks[name] = _Uplink(iface, self.host.logical_for(iface))
            elif uplink.lost_at is not None:
                log.warning(
                    "uplink of %s has its route back after %.0f s and %d repair steps",
                    name,
                    now - uplink.lost_at,
                    uplink.steps,
                )
                self._uplinks[name] = _Uplink(iface, uplink.logical)
            return
        if uplink is None or uplink.logical is None:
            return
        if uplink.owed_up:
            # Whether it answers or not: the last packet can be older than the restart.
            if now >= uplink.next_at:
                self._pay_up(uplink, uplink.logical, now)
        elif answering:
            uplink.lost_at = None
        elif uplink.lost_at is None:
            uplink.lost_at, uplink.next_at, uplink.steps = now, now + RENEW_AFTER_S, 0
        elif now >= uplink.next_at:
            self._step(name, uplink, uplink.logical, now)

    def _step(self, name: str, uplink: _Uplink, logical: str, now: float) -> None:
        reason = _hands_off(self.host.status(logical))
        if reason is not None:
            if reason != uplink.left_alone:
                log.warning("uplink of %s has no route and is left alone: %s", name, reason)
            uplink.left_alone = reason
            uplink.next_at = now + RENEW_AFTER_S
            return
        uplink.left_alone = None
        if uplink.steps == 0:
            log.warning("uplink of %s has no route: asking for a renew", name)
            wait = RESTART_AFTER_S
        else:
            log.warning("uplink of %s still has no route: restarting its interface", name)
            wait = min(RESTART_CEILING_S, RESTART_AGAIN_S * 2 ** min(uplink.steps - 1, 8))
        uplink.steps += 1
        uplink.next_at = now + wait
        if uplink.steps == 1:
            self.host.renew(logical)
        else:
            # Owed before it is tried: a restart cut short leaves it down.
            uplink.owed_up, uplink.ups, uplink.next_at = True, 0, now + UP_AGAIN_S
            self._note_owed()
            if self.host.restart(logical):
                uplink.owed_up, uplink.next_at = False, now + wait

    def _pay_up(self, uplink: _Uplink, logical: str, now: float) -> None:
        """Bring up what a restart left down.

        `down` cleared autostart, so that alone is nobody's choice here. Without a link
        or a configuration there is nothing to bring up yet.
        """
        uplink.ups += 1
        uplink.next_at = now + min(RESTART_CEILING_S, UP_AGAIN_S * 2 ** min(uplink.ups, 8))
        status = self.host.status(logical)
        if status is None or not status.get("available", True):
            return
        if status.get("up") or self.host.up(logical):
            uplink.owed_up, uplink.next_at = False, now + RESTART_AFTER_S


def _read_owed(path: Path | None) -> dict[str, tuple[str, str]]:
    if path is None:
        return {}
    try:
        owed = json.loads(path.read_text(encoding="utf-8"))
        return {str(name): (str(iface), str(logical)) for name, (iface, logical) in owed.items()}
    except FileNotFoundError:
        return {}
    except (OSError, ValueError, TypeError, AttributeError) as exc:
        log.warning("cannot read which uplinks the last agent took down: %s", exc)
        return {}


def _hands_off(status: dict[str, Any] | None) -> str | None:
    """Why an interface must not be touched, or None."""
    if status is None:
        return "it is no longer configured"
    if not status.get("autostart", True):
        return "it was taken down on purpose"
    if not status.get("available", True):
        return "it has no link"
    return None
