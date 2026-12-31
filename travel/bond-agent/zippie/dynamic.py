"""Legs that announce themselves, and disappear when they stop.

WHY THIS EXISTS. Every leg used to be a static entry in zippie.toml, because
the design began with PHYSICAL uplinks - an ethernet port, a dongle, a radio.
Those really are fixed: eth0 is eth0 next week.

Phone legs were then bolted onto the same model and they are nothing like a
port. The address is DHCP so it changes, the phone leaves and comes back, there
may be one or three or none, and none of that belongs in a config file. Every
symptom that followed came from the mismatch:

  - a leg configured for an address a phone held once, months ago
  - 10 MB sprayed into that address with zero bytes back, forever
  - "healthy" reported for it, because a configured leg passes the shallow
    checks that only ask whether an interface exists
  - renaming needing an ssh session, because the name lived in a file

A LEASE, NOT A REGISTRATION. A standby answering local echoes from its original
neighbor gets bounded grace for a late announcement. A phone
that goes into a tunnel, runs out of battery, or is simply put in a bag stops
announcing, and its leg then GOES AWAY rather than becoming another permanent
address nothing answers. That is the entire difference from the config file.

NOT PERSISTED, deliberately. These are restored by the phones re-announcing,
which they do every few seconds anyway. Writing them to disk would recreate the
stale-entry problem through a different door - a leg surviving a reboot that
its phone did not.
"""

from __future__ import annotations

import json
import logging
import re
import threading
import time
from dataclasses import dataclass, field as data_field
from pathlib import Path

# A phone announces every few seconds; three missed announcements is a leg that
# has genuinely gone rather than one that missed a tick behind a bad radio.
DEFAULT_LEASE_S = 45.0
# Cover a delayed renewal of more than twelve minutes, even across promotion.
MAX_STANDBY_AGE_S = 15 * 60
# Five default passes tolerate short radio sleeps and bound silence to about
# 20 seconds for one reserve (three seconds between passes plus one per timeout).
STANDBY_MISS_LIMIT = 5
STANDBY_TIMEOUT_S = 1
# Admission, neighbor identity and echoes must agree on the local interface.
RELAY_BRIDGE = "br-lan"

log = logging.getLogger(__name__)

# Phones that are held (no bound cellular) report on a withdraw and hold no
# lease, so nothing else bounds how many names this can remember.
MAX_WITHDRAWN_REPORTS = 64

# Why a relay stopped is said once, by a phone that then says nothing more. It
# is kept until that phone announces again, or for this long.
STOPPED_REPORT_S = 24 * 3600.0

# Deliberately strict. This name becomes a path name, a metric tag, and a
# dict key, and it arrives over the network.
_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,30}[a-z0-9]$")


RELAY_FILE = "relay-roster.json"


def relay_bindings(raw: str) -> dict[str, tuple[int, str]]:
    """Validate the complete authenticated roster before changing any binding."""
    try:
        rows = json.loads(raw)
    except (TypeError, ValueError) as exc:
        raise ValueError("invalid managed relay roster") from exc
    if not isinstance(rows, list) or len(rows) > 64:
        raise ValueError("invalid managed relay count")
    result: dict[str, tuple[int, str]] = {}
    used = set()
    for row in rows:
        if not isinstance(row, dict) or set(row) != {"name", "listen_port", "announce_token"}:
            raise ValueError("invalid managed relay fields")
        name, port, token = row["name"], row["listen_port"], row["announce_token"]
        if (
            not isinstance(name, str)
            or not _NAME_RE.fullmatch(name)
            or name in result
            or type(port) is not int
            or port != 51999
            or not isinstance(token, str)
            or not re.fullmatch(r"[a-zA-Z0-9_-]{32,128}", token)
            or token in used
        ):
            raise ValueError("invalid or duplicate managed relay binding")
        used.add(token)
        result[name] = (port, token)
    return result


def is_leg_name(name: str) -> bool:
    """Whether `name` may name a leg that arrived over the network."""
    return bool(_NAME_RE.match(name or ""))


# WHY A LEG LEFT, when the phone says so (zippie#522). A phone switched off by its
# owner or by muster says goodbye with reason "off_by_choice". This is an allow-list:
# the reason is only ever logged, echoed back and published in the status document, so
# an unknown one is dropped rather than trusted. A leg that left by choice is not a
# failed path, and nothing here wakes it.
# The rest name what ended a relay nobody switched off (#777); the words are the app's
# WITHDRAW_ constants in LegAnnouncer.kt. The last two are the reasons #651 names. No
# app sends them yet, and the router accepts them ahead of the app on purpose.
WITHDRAW_REASONS = frozenset(
    {
        "off_by_choice",
        "user_stop",
        "self_check",
        "service_stopped",
        "network_lost",
        "data_cap",
        "cellular_unbound",
        "budget_exhausted",
        "roaming",
    }
)

# How many reasons are kept after the legs they explain are gone (#651), and for how
# long. One lease is long enough for a reader to see why a leg went quiet and short
# enough that a stale reason is not mistaken for the present. The count is capped, and
# the oldest goes when it is full, so a caller cannot grow the store without bound.
WITHDRAWN_REASON_MAX = 64


# What the router keeps for a phone it refused because it roams.
ROAMING_REPORT = {"v": 1, "state": "paused", "reason": "roaming"}


class RoamingRefused(ValueError):
    """The phone is on another carrier's network and nobody allowed that."""


def _yes_or_no(name: str, value: object) -> bool:
    if value is not None and type(value) is not bool:
        raise TypeError(f"{name} must be true or false")
    return value is True


def withdraw_reason(value: object) -> str | None:
    """The reason a phone gave for its goodbye, or None when it gave none this router knows."""
    return value if isinstance(value, str) and value in WITHDRAW_REASONS else None


def lan_neighbor(host: str) -> str | None:
    """Pin the complete local bridge entry at announcement. Never learn it from a probe."""
    try:
        lines = Path("/proc/net/arp").read_text().splitlines()
    except OSError as exc:
        log.debug("cannot check relay neighbor: %s", exc)
        return None
    for line in lines:
        fields = line.split()
        if (
            len(fields) == 6
            and fields[0] == host
            and fields[5] == RELAY_BRIDGE
            and fields[2] == "0x2"
        ):
            return fields[3]
    return None


@dataclass
class DynamicLeg:
    name: str
    label: str
    host: str
    port: int
    expires_at: float
    weight: int = 60
    # None means "I did not ask for a tier", which is NOT the same as asking
    # for 1. Tier 1 is the most-preferred tier, so defaulting silence to it
    # made a phone that mentioned nothing evict every leg the operator had
    # demoted - the bond ran on one leg for an hour on 2026-08-08 (#67).
    # Resolved at reconcile time to whatever tier is already carrying.
    tier: int | None = None
    # Reported by the phone after a lookup bound to its own cellular path.
    # The router cannot infer this from br-lan without naming its own egress.
    isp_name: str | None = None
    relay_stats: dict | None = None
    # The relay's own account of its state, validated against the shared
    # vocabulary in docs/leg-report/. Replaced by every announce, so a renewal
    # from an older app that sends none leaves none.
    leg_report: dict | None = None
    leg_report_at: float = 0.0
    managed: bool = False
    # The phone whose certificate made this announce (#167). None for the shared
    # token, which every phone holds and which therefore names nobody.
    device_id: str | None = None
    announced_at: float = 0.0
    neighbor: str | None = data_field(default=None, repr=False)
    lease_until: float = 0.0
    standby_misses: int = 0

    def same_neighbor(self) -> bool:
        return self.neighbor is not None and lan_neighbor(self.host) == self.neighbor

    def available(self, now: float) -> bool:
        # Recheck at admission: the address may change hands between probes.
        return now < self.expires_at and (now < self.lease_until or self.same_neighbor())

    @property
    def relay_endpoint(self) -> str:
        return f"{self.host}:{self.port}"


def announce_host(claimed: str, observed: str) -> str:
    """Which address the router should dial, given what the phone said and
    where its announce actually came from (#252).

    THE PACKET BEATS THE CLAIM. A phone cannot know which of its addresses this
    router can route to, and one on two networks at once will guess wrong.
    Measured 2026-08-19: an iPhone cabled onto the LAN by USB-C ethernet while
    still on the house wifi announced `endpoint=10.0.0.22 by=10.99.0.241` - it
    offered its wifi address, which is behind a different router, and the leg
    was dialled somewhere that could never answer. It sat in the bond at weight
    0 with nothing saying why. The announce ARRIVED on a socket, so its source
    is by construction an address that reaches the phone; the body is a guess.

    BUT ONLY WHEN THE SOURCE IS ITSELF DIALLABLE. The console binds 0.0.0.0 and
    is reachable over loopback and over the tailnet, and neither a 127.x nor a
    100.64/10 source is an address this router can dial on its LAN. Preferring
    those blindly would refuse announces that work today - turning a fix for one
    phone into an outage for the rest - so a non-private source falls back to
    the claim, which is exactly the pre-#252 behaviour.

    A pure function on purpose: the interesting cases are two addresses that
    disagree, and a test that has to stand up an HTTP server to reach them can
    only ever exercise the one source address the loopback interface gives it.
    """
    return observed if is_private_v4(observed) else claimed


# Only bounded, known values may leave the router. Treat malformed diagnostics
# as missing so a reporting bug can never cost a phone its lease.
_RELAY_LABELS = {
    "listener": ("starting", "ready", "waiting", "failed", "cancelled", "unknown"),
    "refused_source": ("ipv4", "ipv6", "ipv6-mapped", "name", "other"),
    "last_error": (
        "wifi listener restart failed",
        "wifi listener not usable yet",
        "wifi listener",
        "cellular retry failed",
        "cellular not usable yet",
        "cellular",
        "dropped upstream",
        "up",
        "down",
        "router receive",
        "refused a non-local source",
        "other",
    ),
}


def _relay_stats(value: object) -> dict | None:
    if not isinstance(value, dict) or "listener" not in value:
        return None
    result = {}
    for field, choices in _RELAY_LABELS.items():
        if field in value:
            if value[field] not in choices:
                return None
            result[field] = value[field]
    for field in ("from_router", "refused", "errors", "first_ms", "last_ms"):
        if field.endswith("_ms") and result["from_router"] == 0:
            if field in value:
                return None
            continue
        number = value.get(field)
        if type(number) is not int or not 0 <= number <= 2**53 - 1:
            return None
        result[field] = number
    return result


# THE SHARED LEG-REPORT VOCABULARY, version 1. Defined once in
# docs/leg-report/schema.json; tests/test_leg_report.py loads the fixtures there
# so a rename fails every layer together. Labels only: nothing free-form may
# leave this function, because the hub renders what it returns.
LEG_REPORT_VERSION = 1
LEG_REPORT_STATES = (
    "carrying",
    "ready_idle",
    "cellular_not_ready",
    "dropped_upstream",
    "listener_not_ready",
    "paused",
    "stopped",
)
# Said only with "stopped", and only on a goodbye: a phone that announces has
# not stopped.
LEG_REPORT_STOP_REASONS = (
    "stopped_by_owner",
    "other_vpn_active",
    "wifi_changed",
    "configuration_changed",
    "relay_failed",
    "stopped_by_system",
)
LEG_REPORT_REASONS = (
    "cellular_unusable",
    "cellular_lost",
    "dropped_upstream",
    "listener_failed",
    "budget_spent",
    "roaming",
    "other",
    *LEG_REPORT_STOP_REASONS,
)
_LEG_REPORT_QUIET_STATES = ("carrying", "ready_idle")


def _reason_fits(state: str, reason: str) -> bool:
    if state in _LEG_REPORT_QUIET_STATES:
        return False
    return reason == "other" or (reason in LEG_REPORT_STOP_REASONS) == (state == "stopped")


def _leg_report(value: object, *, goodbye: bool = False) -> dict | None:
    """The report, or None when any part of it is not in the vocabulary.

    Only the REPORT is dropped; the caller keeps the lease, so a newer app
    cannot cost an older router a leg.
    """
    if not isinstance(value, dict) or set(value) - {"v", "state", "reason"}:
        return None
    version = value.get("v")
    if type(version) is not int or version != LEG_REPORT_VERSION:
        return None
    state = value.get("state")
    if not isinstance(state, str) or state not in LEG_REPORT_STATES:
        return None
    if state == "stopped" and not goodbye:
        return None
    result: dict = {"v": version, "state": state}
    if "reason" in value:
        reason = value["reason"]
        if (
            not isinstance(reason, str)
            or reason not in LEG_REPORT_REASONS
            or not _reason_fits(state, reason)
        ):
            return None
        result["reason"] = reason
    return result


def _normalize_isp_name(value: str | None) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise TypeError("isp_name must be text")
    value = value.strip()
    if not value:
        return None
    if len(value) > 64 or any(
        not character.isascii() or not character.isprintable() for character in value
    ):
        raise ValueError("isp_name must be at most 64 printable ASCII characters")
    return value


class DynamicLegs:
    """Announced legs, with leases."""

    def __init__(self, clock=time.monotonic) -> None:
        self._lock = threading.Lock()
        self._legs: dict[str, DynamicLeg] = {}
        self._clock = clock
        self._waiting: dict[str, float] = {}
        self._retry_after: dict[str, float] = {}
        # name -> (reason, when it stops being kept). Never a leg, a lease or a route.
        self._withdrawn: dict[str, tuple[str, float]] = {}
        # name -> (report, arrival) from a withdraw. Words about a phone that is
        # NOT a leg: nothing that builds a path, a link or a route reads this.
        self._withdrawn_reports: dict[str, tuple[dict, float]] = {}

    def announce(
        self,
        *,
        name: str,
        host: str,
        port: int,
        label: str = "",
        weight: int = 60,
        tier: int | None = None,
        isp_name: str | None = None,
        lease_s: float = DEFAULT_LEASE_S,
        relay_stats: object = None,
        leg_report: object = None,
        managed: bool = False,
        device_id: str | None = None,
        roaming: object = None,
        roaming_allowed: object = None,
    ) -> DynamicLeg:
        """Accept or renew a leg. Raises TypeError for wrong types and ValueError for unusable values.

        A PHONE THAT ROAMS IS REFUSED, and loses the lease it had: the data is
        not its own carrier's and may cost its owner. Without a lease it is no
        reserve either. Only `roaming_allowed`, a switch on the phone, says
        otherwise. An app that says nothing is an older one and is taken as before.

        VALIDATED HARD, because this is the one path where a leg's identity
        comes off the network rather than out of a file an operator wrote. A
        name that is not a plain slug would land in metric tags and path keys.
        """
        if not is_leg_name(name):
            raise ValueError("name must be 2-32 chars of a-z, 0-9 and dashes")
        if not is_private_v4(host):
            # The router dials this address on its own LAN. A public address
            # would make the router a reflector pointed wherever the caller
            # liked.
            raise ValueError("host must be a private IPv4 address on this LAN")
        if not (1 <= int(port) <= 65535):
            raise ValueError("port must be 1..65535")
        if not (0 <= int(weight) <= 1000):
            raise ValueError("weight must be 0..1000")
        # Validated only when STATED. Relaxing the default must not relax the
        # check: this still arrives over the network.
        if tier is not None and not (1 <= int(tier) <= 99):
            raise ValueError("tier must be 1..99")
        isp_name = _normalize_isp_name(isp_name)
        allowed = _yes_or_no("roaming_allowed", roaming_allowed)
        if _yes_or_no("roaming", roaming) and not allowed:
            self.withdraw(name, "roaming", leg_report=ROAMING_REPORT)
            raise RoamingRefused("this phone is roaming and roaming is not allowed on it")
        lease = max(5.0, min(float(lease_s), 300.0))

        # ONE STEP under the lock, the neighbour table included: a goodbye comes
        # before this announce or after it, and never in between to be undone.
        with self._lock:
            now = self._clock()
            leg = DynamicLeg(
                name=name,
                label=(label or name)[:64],
                host=host,
                port=int(port),
                weight=int(weight),
                tier=(None if tier is None else int(tier)),
                isp_name=isp_name,
                relay_stats=_relay_stats(relay_stats),
                leg_report=_leg_report(leg_report),
                leg_report_at=now,
                neighbor=lan_neighbor(host),
                lease_until=now + lease,
                expires_at=now + lease,
                managed=managed,
                device_id=device_id,
                announced_at=now,
            )
            self._legs[name] = leg
            # The phone is back, so whatever it said when it left is over (#651, #686).
            self._withdrawn.pop(name, None)
            self._withdrawn_reports.pop(name, None)
        return leg

    def confirm_standby(
        self, leg: DynamicLeg, replied: bool, interval: float, *, promoted: bool = False
    ) -> None:
        """Only a reply earns grace. Misses spend the existing time budget."""
        with self._lock:
            now = self._clock()
            if self._legs.get(leg.name) is not leg or now >= leg.expires_at:
                return
            if not leg.same_neighbor():
                leg.expires_at = leg.lease_until
                return
            if promoted:
                # A silent handoff may shorten grace, never slide it forward.
                deadline = now + 2 * interval
                if not replied:
                    leg.expires_at = min(leg.expires_at, max(leg.lease_until, deadline))
                    return
            elif replied:
                leg.standby_misses = 0
                deadline = now + STANDBY_MISS_LIMIT * (interval + STANDBY_TIMEOUT_S)
            else:
                leg.standby_misses += 1
                if leg.standby_misses >= STANDBY_MISS_LIMIT:
                    leg.expires_at = leg.lease_until
                return
            limit = leg.announced_at + MAX_STANDBY_AGE_S
            leg.expires_at = max(leg.lease_until, min(deadline, limit))

    def require_rejoin(self, answered: set[str], *, paused: bool) -> list[str]:
        """Expire only a managed leg renewed through a full unanswered lease.

        A control tick is not a heartbeat. Measure the separation between
        actual renewals. A retry budget survives the forced withdrawal.
        """
        with self._lock:
            now = self._clock()
            retry = []
            self._retry_after = {k: v for k, v in self._retry_after.items() if v > now}
            for name, leg in self._legs.items():
                if paused or not leg.managed or name in answered or leg.expires_at <= now:
                    self._waiting.pop(name, None)
                    continue
                since = self._waiting.setdefault(name, leg.announced_at)
                if leg.announced_at - since >= DEFAULT_LEASE_S and name not in self._retry_after:
                    retry.append(name)
            for name in retry:
                del self._legs[name]
                self._waiting.pop(name, None)
                self._retry_after[name] = now + 300
            return retry

    def withdraw(self, name: str, reason: object = None, *, leg_report: object = None) -> bool:
        """An explicit goodbye, so a phone that stops relaying on purpose does
        not linger for a whole lease.

        A reason this router knows (#651) is kept for one lease after the goodbye,
        so the status document can say why the leg went quiet. `leg_report` says
        more, from a phone that is held and so does not announce (#686), or from
        one whose relay has stopped (#691). It is kept for one lease or, for a
        stop, until the phone announces again and at most a day. Both are notes
        only: nothing here makes a leg, a lease or a route of them, and a word
        that is not in the vocabulary is dropped.
        """
        reason = withdraw_reason(reason)
        known = isinstance(name, str) and is_leg_name(name)
        report = _leg_report(leg_report, goodbye=True) if known else None
        with self._lock:
            self._waiting.pop(name, None)
            if reason is not None and known:
                now = self._clock()
                # Expired first, so a store nobody read cannot push out a live reason.
                self._withdrawn = {n: v for n, v in self._withdrawn.items() if v[1] > now}
                # Re-inserted, so "the oldest goes" counts from the LATEST goodbye.
                self._withdrawn.pop(name, None)
                self._withdrawn[name] = (reason, now + DEFAULT_LEASE_S)
                while len(self._withdrawn) > WITHDRAWN_REASON_MAX:
                    del self._withdrawn[next(iter(self._withdrawn))]
            if reason is not None and known:
                # A newer goodbye that brings no report ends the older report: a
                # stop kept for a day must not outvote it. The other way round the
                # reason stays, because a held phone gives it once and then
                # repeats only the report.
                self._withdrawn_reports.pop(name, None)
            if report is not None:
                # Expired first, so a store nobody read cannot push out a live one.
                self._drop_old_reports(self._clock())
                # Re-inserted, so the oldest arrival is always first out.
                self._withdrawn_reports.pop(name, None)
                while len(self._withdrawn_reports) >= MAX_WITHDRAWN_REPORTS:
                    del self._withdrawn_reports[next(iter(self._withdrawn_reports))]
                self._withdrawn_reports[name] = (report, self._clock())
            return self._legs.pop(name, None) is not None

    def withdrawn(self) -> list[tuple[str, str]]:
        """The reasons phones gave for legs that are gone, oldest first.

        Expiry happens HERE, as it does for legs: a caller never sees a reason
        the clock has already killed.
        """
        with self._lock:
            return self._reasons(self._clock())

    def _reasons(self, now: float) -> list[tuple[str, str]]:
        """The caller holds the lock, here and in `_reports`."""
        for name in [n for n, (_, until) in self._withdrawn.items() if until <= now]:
            del self._withdrawn[name]
        return [(name, reason) for name, (reason, _) in self._withdrawn.items()]

    def absent(self) -> tuple[list[tuple[str, str]], dict[str, dict], frozenset[str]]:
        """The reasons, the reports and the names that hold a lease, in one step.

        One by one, a phone that announces in between would keep one half of its
        goodbye.
        """
        with self._lock:
            now = self._clock()
            live = frozenset(n for n, leg in self._legs.items() if leg.available(now))
            return self._reasons(now), self._reports(now), live

    def _drop_old_reports(self, now: float) -> None:
        """Forget reports past their time. The caller holds the lock."""
        self._withdrawn_reports = {
            name: (report, at)
            for name, (report, at) in self._withdrawn_reports.items()
            if now - at < (STOPPED_REPORT_S if report["state"] == "stopped" else DEFAULT_LEASE_S)
        }

    def withdrawn_reports(self) -> dict[str, dict]:
        """Each absent phone's latest report with its age, while it is still kept."""
        with self._lock:
            return self._reports(self._clock())

    def _reports(self, now: float) -> dict[str, dict]:
        self._drop_old_reports(now)
        return {
            name: {**report, "age_s": round(max(0.0, now - at), 1)}
            for name, (report, at) in self._withdrawn_reports.items()
        }

    def live(self) -> list[DynamicLeg]:
        """Unexpired legs. Expiry happens HERE rather than on a timer, so there
        is no window where a caller sees a leg the clock has already killed."""
        with self._lock:
            now = self._clock()
            gone = [n for n, leg in self._legs.items() if not leg.available(now)]
            for n in gone:
                del self._legs[n]
                self._waiting.pop(n, None)
            return list(self._legs.values())

    def active_at(self, name: str, endpoint: str) -> bool:
        """Check a lease and its address together without advancing expiry."""
        with self._lock:
            leg = self._legs.get(name)
            return bool(leg and leg.relay_endpoint == endpoint and leg.available(self._clock()))

    def remaining(self, name: str) -> float | None:
        return self.lease_snapshot(name)[0]

    def lease_snapshot(self, name: str, endpoint: str = "") -> tuple[float | None, dict | None]:
        """Read time and observations from the same lease, even during a move."""
        with self._lock:
            leg = self._legs.get(name)
            if leg is None:
                return None, None
            now = self._clock()
            remaining = leg.expires_at - now if leg.available(now) else 0.0
            if remaining and leg.relay_endpoint == endpoint and leg.relay_stats:
                return remaining, leg.relay_stats.copy()
            return remaining, None

    def device_snapshot(self, name: str, endpoint: str = "") -> str | None:
        """The device whose certificate holds the current lease, if one does."""
        with self._lock:
            leg = self._legs.get(name)
            if leg is None or leg.relay_endpoint != endpoint or not leg.available(self._clock()):
                return None
            return leg.device_id

    def report_snapshot(self, name: str, endpoint: str = "") -> dict | None:
        """The relay's latest report with its age, for the current lease only.

        None when there is no lease, the lease has moved to another endpoint,
        or the last announce carried no valid report.
        """
        with self._lock:
            leg = self._legs.get(name)
            if (
                leg is None
                or leg.leg_report is None
                or leg.expires_at <= self._clock()
                or (endpoint and leg.relay_endpoint != endpoint)
            ):
                return None
            age = max(0.0, self._clock() - leg.leg_report_at)
            return {**leg.leg_report, "age_s": round(age, 1)}


def is_private_v4(host: str) -> bool:
    parts = (host or "").split(".")
    if len(parts) != 4:
        return False
    try:
        a, b, _c, _d = (int(p) for p in parts)
    except ValueError:
        return False
    if not all(0 <= int(p) <= 255 for p in parts):
        return False
    if a == 10:
        return True
    if a == 192 and b == 168:
        return True
    return bool(a == 172 and 16 <= b <= 31)
