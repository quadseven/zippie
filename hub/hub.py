#!/usr/bin/env python3
"""The zippie hub: one page for every node running zippie.

WHAT CHANGED. Until now zippie was one router and the hub was a reverse proxy
to that router's own console, so "the hub" and "the router" were the same page.
There are now two KINDS of node and the distinction is the whole point:

  a ROUTER is a place - legs of its own, other devices behind it, stays put
  a CLIENT is a person - two legs, moves, and reports from outside any network
                          zippie controls

POLLED, NOT PUSHED, for routers. A router sits on the tailnet at a known name
and answering a GET is the least state it can hold. Clients are the opposite:
they are behind carrier NAT on a phone that sleeps, so they PUSH, and the hub's
job for them is remembering the last thing they said and how long ago.

NOTHING IS INVENTED HERE. A node the hub cannot reach is reported unreachable;
it is never carried forward from its last good sample, because a fleet page is
exactly where a stale green row is invisible.

THE SAME RULE GOVERNS /api/status, which is answered from the poller's snapshot
rather than re-fetched (#70): the answer carries its own age, a failed poll is
reported unreachable rather than papered over with the last good sample, and a
sample the poller has stopped refreshing expires instead of being served
forever. Serving cached data is fine; serving it as though it were live is not.

AND THE HUB IS THE ONLY THING THAT CAN WATCH A ROUTER DIE (#272). Every other
monitor on this fleet asks the router to report its own death: the agent's
telemetry rides the bond, so "no leg is carrying" and "the agent cannot tell
anyone" are one condition, indistinguishable from outside. The bond went down
three times in a week and nothing alerted, any of the three times. The hub sits
at home on mains power and wired internet, outside the thing that fails, and
already knew - it just never said anything a monitor could read. It does now:
see THE OUTSIDE OBSERVER below.
"""

from __future__ import annotations

import errno
import gzip
import hashlib
import http.client
import io
import itertools
import json
import logging
import math
import os
import re
import secrets
import threading
import time
import urllib.error
import urllib.request
import zlib
from collections import deque
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from urllib.parse import parse_qs, unquote, urlsplit
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, NamedTuple

log = logging.getLogger("zippie.hub")

# A ConfigMap mount is FLAT - it cannot nest a static/ directory without a
# subPath per file - so the location is configurable rather than assumed.
# Hardcoding the subdirectory would have 404'd every asset in the cluster while
# working perfectly on a laptop.
STATIC = Path(os.environ.get("ZIPPIE_HUB_STATIC") or Path(__file__).parent / "static")
POLL_INTERVAL_S = 5.0
# Lease TTL for HA pollers sharing a RWX state directory.
# Three poll intervals so one slow cycle never triggers failover, while a
# dead leader hands over within ~15 s.
POLLER_LEASE_TTL_S = 3 * POLL_INTERVAL_S
# How long poll_routers gives one router before abandoning that cycle's fetch.
# A named constant because the staleness cap below is DERIVED from it: the two
# have to move together, or lengthening the poll timeout starts reporting slow
# routers as stale ones.
ROUTER_POLL_TIMEOUT_S = 4.0
# How many poll cycles a cached sample may go unrefreshed before /api/status
# refuses to present it as the router's current state. See status_max_age_s.
STATUS_STALE_CYCLES = 3
# A client that has not pushed in this long is reported stale rather than
# dropped. Disappearing from the list would read as "not a problem".
CLIENT_STALE_S = 30.0
# How old a home-end traffic witness may be before the hub treats it as stale
# and declines to call a blind router either blind or down (#707).
HOME_WITNESS_STALE_S = 30.0
# A report name longer than this is refused, and so is a new name once this many
# distinct clients are retained. Without both, one token holder could grow the
# registry by name alone (#392). A household's phones number in single digits.
CLIENT_NAME_MAX = 64
CLIENT_MAX = 256
CLIENT_LEG_MAX = 64
# An unauthenticated request that makes the hub fetch from the router (/api/series,
# or /api/status?live=1) is let through at most once per this many seconds, hub
# wide. Each one spends the bond's data (a bare series is about 366 KB), and the
# dashboard and both apps read these paths without a token, so the answer cannot
# be a login. A caller holding the report token is not limited (#392).
LIVE_MIN_INTERVAL_S = 2.0
# On-demand in-memory cache TTL for /api/series, keyed per router. Refreshed
# only when a client asks for history (never polled in the background when
# idle), and long enough to coalesce bursts of dashboard and mobile reads.
SERIES_CACHE_TTL_S = 5.0
# Upstream fetch timeout for /api/series over a slow bonded WAN link.
SERIES_FETCH_TIMEOUT_S = 45
# How many requests may wait for a router's history at once. The rest are told
# to come back: a slow router must not hold every connection the hub has, or
# /livez goes unanswered and the pod is restarted (_MAX_CONNECTIONS).
SERIES_WAITING_MAX = 8
# The same for reads that go straight to the router (`?live=1`).
LIVE_READS_MAX = 8
# The largest answer a router may give, packed or not. An hour of history is
# about half a megabyte; the pod has 192.
ROUTER_BODY_MAX = 8 * 1024 * 1024
# Largest /api/report body the hub will read. A ceiling rather than a guess: a
# real report is a few hundred bytes, and Content-Length is attacker-controlled,
# so the bound is what stops one request from tying up a thread and the memory
# behind it. Named because the refusal message quotes the same number, and the
# two silently disagreeing is exactly the sort of thing nobody notices.
REPORT_MAX_BYTES = 262144
# Per-socket read/write timeout on accepted client connections. Bounds stalled
# headers and partial POST bodies without cutting short upstream proxy_to_router
# fetches (which wait on a separate urllib socket with its own 45 s / 10 s budget).
_REQUEST_TIMEOUT_S = 10.0
# Maximum concurrent client connections held by the hub HTTP server. Excess
# connections are closed immediately before spawning a worker thread so stalled
# clients cannot exhaust threads, file descriptors, or the pod memory limit.
_MAX_CONNECTIONS = 32


# ---------------------------------------------------------------------------
# REQUESTS ARE LOGGED, NOT TRACED (#406).
#
# This hub used to hand-roll Datadog APM spans from here - PUT at a
# trace-agent's traces intake over a unix socket, by hand because a tracer
# library has
# no integration for stdlib http.server and the hub is stdlib-only on
# purpose. Datadog is OFF across the estate (since 2026-10-05) and its agent
# is retired, so the emitter went with it, and the hub went back to the one
# channel it has always had: its own log. Every finished request is one
# structured line (see log_request), carrying method, route, status and
# duration. Choosing a new metrics or tracing backend is a separate
# decision, not part of dropping the retired one.
#
# ROUTE NAMES MUST BE BOUNDED: the static handler serves whatever filename
# is asked for, including hostile ones, so using the raw path as the route
# would let any caller mint unlimited routes - and pin a traversal attempt
# at the top of the list. Anything not in this set collapses into one
# bucket. The real path is carried as a value instead, scrubbed and
# truncated rather than unbounded (see log_value).
# ---------------------------------------------------------------------------

_KNOWN_ROUTES = frozenset(
    {
        "/api/nodes",
        "/api/status",
        "/api/series",
        "/api/report",
        "/api/home-witness",
        "/api/leg-after-update",
        "/livez",
        "/readyz",
    }
)
_STATIC_ROUTE = "/static/*"
# Answered about, or from, the first configured router. See serve_primary.
_PRIMARY_ROUTES = frozenset({"/api/status", "/api/series", "/api/leg-after-update"})


def request_route(path: str) -> str:
    """The bounded route name for a request path."""
    bare = path.split("?", 1)[0]
    return bare if bare in _KNOWN_ROUTES else _STATIC_ROUTE


# ---------------------------------------------------------------------------
# THE OUTSIDE OBSERVER: what the hub sees about each router (#272).
#
# WHY THIS EXISTS. Every zippie monitor before this one asked the router
# to report its own death. The agent's telemetry rides the bond, so "no
# leg is carrying" and "the agent cannot tell anyone" are THE SAME
# CONDITION - the outage and the cannot-report are one event. The bond
# went down three times in a week and nothing alerted, any of the three
# times. On 2026-08-22 the router was up for 598 minutes with zero
# carrying legs; its own view knew exactly what was wrong and could not
# leave the building.
#
# The hub is the one component that can see it. It is at home, on mains
# power and wired internet, outside the thing that fails, and it has been
# polling every router every POLL_INTERVAL_S since it existed. It just
# never said what it saw anywhere a reader could find it.
#
# AN EXPLICIT VALUE, NEVER AN ABSENCE. This is the whole design, and
# getting it wrong makes the rest worthless. A reading that merely STOPS
# ARRIVING cannot be told from a hub that is itself down, and that is
# exactly what defanged the only existing monitor that fired on silence:
# the agent is STOPPED whenever the router parks on home wifi, so silence
# is its resting state, and a no-data alarm would cry wolf on every
# correct stop. So every poll cycle logs a reading for every configured
# router, INCLUDING the values that mean broken. Zero is a measurement
# here. Nothing is not.
#
# FOUR VALUES, BECAUSE THERE ARE FOUR FACTS WITH DIFFERENT FIXES:
#
#   reachable      1 if anything answered at the router's address at all
#   answering      1 if the agent returned a usable status document
#   carrying_legs  how many legs are carrying, or `unknown` when the router did
#                  not answer (answering=0), so nobody could count them
#   config_error   1 if the hub had no usable address to poll at all (#17)
#
# reachable=1 answering=0 is the router PARKED AT HOME with the agent
# stopped on purpose - its normal resting state, and the thing a naive
# alarm pages on at 3am for nothing. reachable=0 is the box islanded: no
# uplink, gone from the tailnet, which is the outage nothing could see.
# Today both read as silence, and collapsing them is the defect this
# closes.
#
# THESE WERE DOGSTATSD GAUGES once, sent to the local Datadog agent under
# names in a shared custom.* namespace. Datadog is OFF (since 2026-10-05)
# and its agent is retired, so the readings are logged as structured
# lines instead (#406): one `router_health` line per router per poll
# cycle, in this hub's own log stream, under the same four names as keys.
# Nothing is sent anywhere. Choosing a new metrics backend is a separate
# decision, not part of dropping the retired one.
# ---------------------------------------------------------------------------

# Errnos that mean SOMETHING WAS THERE. A refusal is a reply: the box is on the
# network and its kernel sent a RST because nothing is listening on that port,
# which is precisely the router parked at home with the agent deliberately
# stopped. A timeout, a name that does not resolve, an unreachable network -
# those are the opposite, and nothing answered at all.
#
# MEASURED FROM THE RUNNING HUB POD on 2026-08-22, not reasoned about:
#   closed port on a live tailnet peer -> URLError(ConnectionRefusedError(111)), 0.12 s
#   absent tailnet address             -> URLError(TimeoutError), the full timeout
#   name that does not resolve         -> URLError(gaierror(-2))
# ECONNRESET and EPIPE join ECONNREFUSED because a connection torn down
# mid-response is still evidence the peer existed.
_HOST_ANSWERED_ERRNOS = frozenset({errno.ECONNREFUSED, errno.ECONNRESET, errno.EPIPE})


def host_answered(exc: BaseException) -> bool:
    """Did anything answer at the router's address, even to refuse us?

    THIS IS THE FACT THAT KEEPS THE ALARM QUIET WHEN IT SHOULD BE, and it is
    the reason a poll failure is not one fact but two. The agent is stopped
    whenever the router parks on home wifi, so a failed poll is the NORMAL
    state most of the time - and an alarm that cannot tell that from a box with
    no uplink is the 3-day monitor all over again, which notifies nobody
    because it had to be defanged to stay usable.

    A refusal means the router is on the network and chose not to serve us. A
    timeout means the router is not on the network. One is a parked car, the
    other is #272.
    """
    if isinstance(exc, urllib.error.HTTPError):
        # A status line came back: the agent is there and unhappy, which is a
        # different problem from the box being gone.
        return True
    if isinstance(exc, (ValueError, http.client.HTTPException)):
        # json.load failed, the answer was cut short, or it was not an object. Something served a
        # body, so something is there.
        return True
    # urllib wraps the real error in URLError.reason; a bare OSError carries it
    # directly. Both shapes reach here, so both are unwrapped.
    reason = getattr(exc, "reason", None)
    err = reason if isinstance(reason, BaseException) else exc
    return isinstance(err, OSError) and err.errno in _HOST_ANSWERED_ERRNOS


# THE LEG-REPORT VOCABULARY, version 1, as the hub accepts it. The router has
# already validated it; the hub checks again because the status document is read
# off the network and the page renders what comes out of here. The words are
# defined once in docs/leg-report/schema.json and tests/test_hub_leg_report.py
# fails if this copy drifts from it.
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
# A relay renews every 15 s. Four missed renewals is a stale report: shown with
# its age, never allowed to override what the router measured.
LEG_REPORT_FRESH_S = 60.0
# A relay that stopped says so once and then nothing more, so its report stays
# true for as long as the router keeps it.
STOPPED_REPORT_S = 24 * 3600.0


def _leg_report(leg: dict) -> dict | None:
    """The leg's relay report if it is wholly in the vocabulary, else None."""
    report = leg.get("leg_report")
    if not isinstance(report, dict) or set(report) - {"v", "state", "reason", "age_s"}:
        return None
    if type(report.get("v")) is not int or report["v"] != LEG_REPORT_VERSION:
        return None
    state = report.get("state")
    if not isinstance(state, str) or state not in LEG_REPORT_STATES:
        return None
    age = report.get("age_s")
    if type(age) not in (int, float) or not 0 <= age < float("inf"):
        return None
    if "reason" in report:
        reason = report["reason"]
        if (
            not isinstance(reason, str)
            or reason not in LEG_REPORT_REASONS
            or state in ("carrying", "ready_idle")
            or (
                reason != "other"
                and (reason in LEG_REPORT_STOP_REASONS) != (state == "stopped")
            )
        ):
            return None
    return report


def _with_clean_report(leg: dict) -> dict:
    """The leg with an out-of-vocabulary report removed, never the leg itself."""
    if "leg_report" not in leg or _leg_report(leg) is not None:
        return leg
    return {k: v for k, v in leg.items() if k != "leg_report"}


def _reported_fault(leg: dict) -> str | None:
    """The state a relay gives for not carrying, when it said so freshly.

    A report of "carrying" or "ready_idle" explains nothing here: this is asked
    only about a leg the router cannot hear.
    """
    report = _leg_report(leg)
    if report is None or report["state"] in ("carrying", "ready_idle"):
        return None
    limit = STOPPED_REPORT_S if report["state"] == "stopped" else LEG_REPORT_FRESH_S
    return report["state"] if report["age_s"] <= limit else None


def withdrawn_reports(status: dict | None) -> dict[str, dict]:
    """What phones that are held say about themselves, by name.

    A phone whose cellular is not bound withdraws instead of announcing, so it
    has no leg and no row in `paths`. This only explains an absence: nothing
    here is a leg, and nothing here is counted.
    """
    rows = status.get("withdrawn_legs") if isinstance(status, dict) else None
    if not isinstance(rows, list):
        return {}
    return {
        row["name"]: row["leg_report"]
        for row in rows[:64]
        if isinstance(row, dict)
        and isinstance(row.get("name"), str)
        and _leg_report(row) is not None
    }


def idle_phones(status: dict | None) -> dict[str, float]:
    """Phones the router found on its LAN with no relay running, by name.

    The router's own finding, so it covers a phone whose app says nothing when
    it stops. The value is how many seconds that has been so.
    """
    rows = status.get("idle_phones") if isinstance(status, dict) else None
    if not isinstance(rows, list):
        return {}
    return {
        row["name"]: row["age_s"]
        for row in rows[:64]
        if isinstance(row, dict)
        and isinstance(row.get("name"), str)
        and type(row.get("age_s")) in (int, float)
        and 0 <= row["age_s"] < float("inf")
    }


def _off_by_choice(status: dict | None) -> set[str]:
    """Names whose goodbye says relaying was switched off, and nothing else."""
    rows = status.get("withdrawn_legs") if isinstance(status, dict) else None
    if not isinstance(rows, list):
        return set()
    return {
        row["name"]
        for row in rows[:64]
        if isinstance(row, dict)
        and isinstance(row.get("name"), str)
        and row.get("reason") == "off_by_choice"
    }


def _roams(report: dict | None) -> bool:
    """The phone holds itself back because it is on another carrier's network."""
    return report is not None and report.get("reason") == "roaming"


def _choice_leg(name: str, reason: str = "off_by_choice") -> dict:
    """A phone that is absent because it was switched off, or because it roams.

    Not missing and not down: the page must not count it as a failed path.
    """
    return {
        "name": name,
        "by_choice": True,
        "relay_state": reason,
        "state": "absent",
        "in_bond": False,
        "contributing": False,
        "effective_weight": 0,
        "last_error": reason,
        "missing": False,
    }


def _left_network(record: dict) -> dict:
    """A repeater leg whose network was left for another one. Not a fault."""
    return {
        **record,
        "left_network": True,
        "state": "absent",
        "missing": True,
        "in_bond": False,
        "effective_weight": 0,
        "last_error": None,
    }


def bond_legs(status: dict) -> list[dict]:
    """The legs a router's status document describes, ignoring malformed ones.

    DEFENSIVE, AND IT DID NOT USED TO BE. This now runs on the POLL LOOP as
    well as on the request path, and an exception there kills the one thread
    that keeps every router's state current - the hub would go on serving a
    frozen snapshot with nothing saying why, which is a worse version of the
    failure this whole change is about. The document arrives over the network
    from a device that is, by hypothesis, misbehaving, so `paths` being a
    string or holding nulls has to read as "no legs", not as a traceback.
    """
    paths = status.get("paths")
    if not isinstance(paths, list):
        return []
    legs = [
        _with_clean_report(p)
        for p in paths
        if isinstance(p, dict) and (p.get("interface") or p.get("relay_endpoint"))
    ]
    declared = status.get("declared_relays")
    if not isinstance(declared, list):
        return legs
    names = {
        name
        for name in declared[:64]
        if isinstance(name, str)
        and re.fullmatch(r"[a-z0-9][a-z0-9-]{0,30}[a-z0-9]", name)
    }
    held = status.get("bond_standdown") is True
    result = []
    for leg in legs:
        name = _leg_name(leg)
        if name not in names:
            result.append(leg)
            continue
        names.remove(name)
        result.append(_relay_status(leg, held))
    chosen = _off_by_choice(status)
    reports = withdrawn_reports(status)
    for name in sorted(names):
        # A live path already consumed its name above. What remains was
        # declared and is absent. Off by choice is not a failed path.
        if name in chosen:
            result.append(_choice_leg(name))
            continue
        if _roams(reports.get(name)):
            result.append(_choice_leg(name, "roaming"))
            continue
        leg = {"name": name, "missing": True}
        if name in reports:
            leg["leg_report"] = reports[name]
        result.append(_relay_status(leg, held))
    return result


def _relay_status(leg: dict, held: bool) -> dict:
    """A lease proves proximity. Require a measured reply to count a relay."""
    rtt = leg.get("rtt_ms")
    if held:
        verdict = "bypassed"
    elif leg.get("missing"):
        verdict = _reported_fault(leg) or "silent"
    elif type(rtt) not in (float, int) or not 0 < rtt < float("inf"):
        # THE ROUTER MEASURED NO REPLY. If the relay has said, freshly, why it
        # is not carrying, say that instead of the bare heartbeat: the phone
        # knows what the router can only guess. A report of "carrying" is not
        # believed over a silent link, and a stale one is not believed at all.
        verdict = _reported_fault(leg) or "heartbeat_only"
    elif leg.get("contributing") is True:
        return dict(leg, relay_state="carrying")
    else:
        return dict(leg, relay_state="idle")
    return dict(
        leg,
        relay_state=verdict,
        state="down",
        in_bond=False,
        contributing=False,
        effective_weight=0,
        activity="out",
    )


def carrying_legs(legs: list[dict]) -> int:
    """How many of those legs are carrying weight in the bond.

    ONE DEFINITION, TWO READERS. /api/nodes shows this number to a human and
    the health line logs it. If they ever drifted apart, the page and the
    log would disagree about whether the car is online, and the log would
    be the one everybody believed.

    A weight that is not a number counts as no weight rather than raising: see
    bond_legs for why nothing on this path may throw.
    """
    count = 0
    for path in legs:
        weight = path.get("effective_weight")
        if not isinstance(weight, (int, float)) or weight <= 0:
            continue
        if path.get("in_bond") is False:
            continue
        count += 1
    return count


# A value written into a log line is bounded and scrubbed, for the reason
# a statsd tag was: the line is space-delimited key=value, so a router name
# containing a space or a newline would not corrupt one line - it would
# INJECT another, and the hub would be reporting a reading nobody took.
# Router names come from the hub's own config file today, but "this input
# is trusted" is the assumption that ages badly, and the cost of not making
# it is one substitution. Bounded for the same reason route names are: an
# unbounded value is unbounded cardinality in whatever reads the log.
_LOG_VALUE_MAX = 100
_LOG_VALUE_UNSAFE = re.compile(r"[^A-Za-z0-9_\-./:]")


def log_value(value: str) -> str:
    """One log-line value, with anything that could break the line removed."""
    return _LOG_VALUE_UNSAFE.sub("_", value)[:_LOG_VALUE_MAX]


# What `carrying_legs` says when nobody could count: a value, not an absence.
UNKNOWN_LEGS = "unknown"


def bond_verdict(
    status: dict | None,
    reachable: bool,
    config_error: bool = False,
    home_receiving: bool | None = None,
) -> str:
    """What the hub and the home witness together say about the bond (#707).

    Always an explicit word, never omitted:
      carrying          router answered with at least one carrying leg
      down              router answered with 0 carrying legs, or router did not
                        answer (reachable=0) and a fresh home witness received
                        nothing from it
      cannot_see_router router did not answer (reachable=0), but a fresh home
                        witness is receiving packets from it
      parked            router refused (reachable=1, answering=0): parked with
                        the agent stopped, told apart from blind and down
      unknown           hub misconfigured, or router did not answer with no
                        fresh home witness
    """
    if config_error:
        return "unknown"
    if status is not None:
        return "carrying" if carrying_legs(bond_legs(status)) > 0 else "down"
    if reachable:
        return "parked"
    if home_receiving is True:
        return "cannot_see_router"
    if home_receiving is False:
        return "down"
    return "unknown"


def router_health(
    name: str,
    status: dict | None,
    reachable: bool,
    config_error: bool = False,
    home_receiving: bool | None = None,
) -> dict:
    """One poll cycle's path-health reading for one router.

    ALL FIVE VALUES ARE ALWAYS PRESENT. There is no branch here that
    returns fewer and there must never be: the moment a failure produces
    less data than a success, the failure reads as the hub having stopped,
    and the whole point of taking the reading from outside is lost.
    """
    legs = bond_legs(status) if isinstance(status, dict) else []
    return {
        "router": log_value(name),
        "reachable": 1 if reachable else 0,
        "answering": 1 if status is not None else 0,
        # UNKNOWN WHEN THE ROUTER IS NOT ANSWERING, and never 0 (#707). The hub
        # cannot count legs it cannot ask about: on 2026-12-22 it lost its own
        # path to the router and logged 0 for two minutes while the bond was
        # carrying. The key still stays on the line, because a missing one
        # cannot be told from a hub that has stopped. A word and not -1, so a
        # reader that expects a number fails where it can be seen.
        "carrying_legs": UNKNOWN_LEGS if status is None else carrying_legs(legs),
        # #17. 1 means the hub never had a usable address to poll THIS
        # cycle - a fact about the hub's own configuration, not about the
        # router. A reader working from `reachable` alone cannot separate
        # this from a box that is genuinely gone; this value is what lets
        # it.
        "config_error": 1 if config_error else 0,
        "bond": bond_verdict(status, reachable, config_error, home_receiving),
    }


def log_router_health(reading: dict) -> None:
    """Say one router's reading as one structured log line.

    key=value in a fixed order, so the line is greppable by a human and
    parseable by anything that reads the hub's log stream, with no
    dependency on either side beyond the names above.
    """
    log.info(
        "router_health router=%s reachable=%d answering=%d "
        "carrying_legs=%s config_error=%d bond=%s",
        reading["router"],
        reading["reachable"],
        reading["answering"],
        reading["carrying_legs"],
        reading["config_error"],
        reading["bond"],
    )


class PathHealthLog:
    """The poll loop's health sink: each cycle's readings, logged.

    Stands where the DogStatsD emitter stood before #406, and keeps the
    contract that mattered about it: observe_router runs ON THE POLL LOOP,
    does no network I/O, and cannot raise into the loop - a failure to log
    a reading must never stop a router's state being refreshed, because
    that state is what /api/status and /api/nodes serve.
    """

    def observe_router(
        self,
        name: str,
        status: dict | None,
        reachable: bool,
        config_error: bool = False,
        home_receiving: bool | None = None,
    ) -> None:
        """Log one poll cycle's reading for one router. ON THE POLL LOOP."""
        try:
            log_router_health(
                router_health(name, status, reachable, config_error, home_receiving)
            )
        except Exception:  # noqa: BLE001 - a bug here must not stop the poller
            # A logging call does not raise: the logging module routes a
            # handler failure to Handler.handleError, so no inner guard is needed.
            log.debug("router health log failed", exc_info=True)

    def close(self) -> None:
        """Nothing to drain or close: each line is written as it is taken."""


def _parse_since_ms(request_path: str) -> int | None:
    """Return integer `since` query parameter in ms, or None if absent/invalid."""
    if "?" not in request_path:
        return None
    raw = (parse_qs(request_path.split("?", 1)[1]).get("since") or [None])[0]
    if raw is None:
        return None
    try:
        return int(raw)
    except ValueError:
        return None


def _extract_last_t(points: list[dict[str, Any]]) -> int | None:
    """Return the timestamp of the newest point, or None if unavailable."""
    for point in reversed(points):
        t = point.get("t")
        if isinstance(t, (int, float)) and not isinstance(t, bool):
            return int(t)
    return None


def _positive_int(value: Any) -> int | None:
    if isinstance(value, int) and not isinstance(value, bool) and value > 0:
        return value
    return None


def _build_series_snapshot(doc: dict[str, Any], fetched_at: float) -> dict[str, Any]:
    """Normalize a router /api/series payload into a cached snapshot."""
    raw_points = doc.get("points")
    if not isinstance(raw_points, list):
        raw = json.dumps(doc).encode()
        return {
            "points": None,
            "capacity": 0,
            "downsampled": False,
            "last_t": None,
            "fetched_at": fetched_at,
            "raw": raw,
            "gz": gzip.compress(raw, mtime=0),
        }
    points = [p for p in raw_points if isinstance(p, dict)]
    capacity = _positive_int(doc.get("capacity"))
    downsampled = bool(doc.get("downsampled", False))
    payload = {
        "points": points,
        "count": len(points),
        "capacity": capacity if capacity is not None else len(points),
        "downsampled": downsampled,
    }
    raw = json.dumps(payload).encode()
    return {
        "points": points,
        "capacity": payload["capacity"],
        "downsampled": downsampled,
        "last_t": _extract_last_t(points),
        "fetched_at": fetched_at,
        "raw": raw,
        "gz": gzip.compress(raw, mtime=0),
    }


def _merge_series_increment(
    prior: dict[str, Any], inc_doc: dict[str, Any], fetched_at: float
) -> dict[str, Any] | None:
    """Merge an incremental `since=<last_t>` response into `prior`.

    Returns None when a full fetch fallback is needed (empty stale window,
    router restart / non-monotonic timestamp, or downsampled increment).
    """
    raw_inc = inc_doc.get("points")
    if not isinstance(raw_inc, list) or prior["points"] is None:
        return None
    inc_points = [p for p in raw_inc if isinstance(p, dict)]
    if not inc_points or bool(inc_doc.get("downsampled", False)):
        return None
    prior_last_t = prior["last_t"]
    first_t = inc_points[0].get("t")
    if (
        prior_last_t is None
        or not isinstance(first_t, (int, float))
        or isinstance(first_t, bool)
        or first_t <= prior_last_t
    ):
        return None
    merged = list(prior["points"]) + inc_points
    cap = _positive_int(inc_doc.get("capacity")) or prior["capacity"]
    if isinstance(cap, int) and cap > 0 and len(merged) > cap:
        merged = merged[-cap:]
    return _build_series_snapshot(
        {"points": merged, "capacity": cap, "downsampled": prior["downsampled"]},
        fetched_at,
    )


def _finite(text: str) -> float | None:
    number = float(text)
    return number if math.isfinite(number) else None


def read_json(body: str | bytes) -> Any:
    """Parse JSON from a node. NaN and the infinities become null: Python reads
    and writes them, but they are not JSON, and one of them in /api/nodes makes
    a browser refuse the whole page.
    """
    return json.loads(body, parse_constant=lambda _word: None, parse_float=_finite)


def _read_body(resp: http.client.HTTPResponse) -> bytes:
    """A router's whole answer. ValueError when it is too large or cut short."""
    body = resp.read(ROUTER_BODY_MAX + 1)
    if len(body) > ROUTER_BODY_MAX:
        raise ValueError(f"router answer is over {ROUTER_BODY_MAX} bytes")
    if resp.length:
        raise ValueError(f"router answer ended {resp.length} bytes early")
    return body


def _unpack(body: bytes) -> bytes:
    """The gzip body unpacked. ValueError when it is broken or too large."""
    try:
        with gzip.GzipFile(fileobj=io.BytesIO(body)) as packed:
            plain = packed.read(ROUTER_BODY_MAX + 1)
    except (gzip.BadGzipFile, EOFError, zlib.error) as exc:
        raise ValueError(f"corrupt gzip body: {exc}") from exc
    if len(plain) > ROUTER_BODY_MAX:
        raise ValueError(f"router answer unpacks to over {ROUTER_BODY_MAX} bytes")
    return plain


def _http_get_router(url: str, timeout: float) -> tuple[bytes, str]:
    """Perform a validated HTTP(S) GET to a router, always requesting gzip."""
    parsed = urlsplit(url)
    scheme = parsed.scheme.lower()
    if scheme not in ("http", "https"):
        raise ValueError(f"unsupported router URL scheme: {parsed.scheme!r}")
    host = parsed.hostname
    if not host:
        raise ValueError("router URL missing hostname")
    port = parsed.port
    target = parsed.path or "/"
    if parsed.query:
        target = f"{target}?{parsed.query}"
    conn_cls = (
        http.client.HTTPSConnection if scheme == "https" else http.client.HTTPConnection
    )
    conn = conn_cls(host, port=port, timeout=timeout)
    try:
        conn.request("GET", target, headers={"Accept-Encoding": "gzip"})
        resp = conn.getresponse()
        body = _read_body(resp)
        encoding = resp.getheader("Content-Encoding") or ""
        if not 200 <= resp.status < 300:
            raise http.client.HTTPException(f"HTTP {resp.status}")
        return body, encoding
    finally:
        conn.close()


def _fetch_router_series(url: str) -> dict[str, Any]:
    """Fetch /api/series from one router, always requesting gzip over the WAN."""
    body, raw_encoding = _http_get_router(url, SERIES_FETCH_TIMEOUT_S)
    encoding = raw_encoding.strip().lower()
    if encoding == "gzip":
        body = _unpack(body)
    doc = read_json(body)
    if not isinstance(doc, dict):
        raise ValueError(f"series payload was {type(doc).__name__}, not an object")
    return doc


def _refresh_series_snapshot(
    base_url: str, prior: dict[str, Any] | None
) -> dict[str, Any]:
    """Fetch a fresh series snapshot, using incremental `since` when possible."""
    if prior is not None and prior["last_t"] is not None:
        inc_doc = _fetch_router_series(f"{base_url}?since={prior['last_t']}")
        merged = _merge_series_increment(prior, inc_doc, time.monotonic())
        if merged is not None:
            return merged
    full_doc = _fetch_router_series(base_url)
    return _build_series_snapshot(full_doc, time.monotonic())


class _SeriesFlight:
    """In-flight upstream series fetch shared by concurrent waiters."""

    def __init__(self) -> None:
        self.done = threading.Event()
        self.status_code = 502
        self.snapshot: dict[str, Any] | None = None
        self.error_body = b'{"error":"router not answering"}'


class SeriesCache:
    """On-demand per-router series cache with single-flight coalescing.

    Locks are never held across network I/O: the leader releases `_lock`
    before opening the upstream socket and waiters release `_lock` before
    waiting on the flight's event.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._entries: dict[str, dict[str, Any]] = {}
        self._in_flight: dict[str, _SeriesFlight] = {}
        self._waiting = 0

    def _begin_lookup(
        self, router_name: str
    ) -> tuple[
        dict[str, Any] | None,
        _SeriesFlight | None,
        dict[str, Any] | None,
        bool,
    ]:
        with self._lock:
            entry = self._entries.get(router_name)
            if entry is not None and (
                time.monotonic() - entry["fetched_at"] < SERIES_CACHE_TTL_S
            ):
                return entry, None, None, False
            if self._waiting >= SERIES_WAITING_MAX:
                return None, None, None, False
            self._waiting += 1
            existing = self._in_flight.get(router_name)
            if existing is not None:
                return None, existing, None, False
            flight = _SeriesFlight()
            self._in_flight[router_name] = flight
            return None, flight, entry, True

    def _finish_flight(
        self,
        router_name: str,
        flight: _SeriesFlight,
        snapshot: dict[str, Any] | None,
    ) -> None:
        with self._lock:
            if snapshot is not None:
                self._entries[router_name] = snapshot
                flight.status_code = 200
                flight.snapshot = snapshot
            else:
                # Never serve stale series data after router failure.
                self._entries.pop(router_name, None)
                flight.status_code = 502
                flight.snapshot = None
            self._in_flight.pop(router_name, None)
            flight.done.set()

    def get_or_fetch(
        self, router_name: str, base_url: str
    ) -> tuple[int, dict[str, Any] | None, bytes]:
        fresh, flight, prior, is_leader = self._begin_lookup(router_name)
        if fresh is not None:
            return 200, fresh, b""
        if flight is None:
            return 503, None, b'{"error":"router is slow, try again"}'
        try:
            return self._wait_or_fetch(router_name, base_url, flight, prior, is_leader)
        finally:
            with self._lock:
                self._waiting -= 1

    def _wait_or_fetch(
        self,
        router_name: str,
        base_url: str,
        flight: _SeriesFlight,
        prior: dict[str, Any] | None,
        is_leader: bool,
    ) -> tuple[int, dict[str, Any] | None, bytes]:
        if not is_leader:
            flight.done.wait()
            return flight.status_code, flight.snapshot, flight.error_body
        snapshot: dict[str, Any] | None = None
        try:
            snapshot = _refresh_series_snapshot(base_url, prior)
        except (http.client.HTTPException, OSError, ValueError) as exc:
            log.debug("series %s: %s", base_url, exc)
        finally:
            self._finish_flight(router_name, flight, snapshot)
        return flight.status_code, flight.snapshot, flight.error_body


def _leg_name(path: dict) -> str:
    name = path.get("name")
    if isinstance(name, str) and name:
        return name
    link = path.get("link_id")
    if isinstance(link, (int, str)):
        return f"link-{link}"
    return str(path.get("interface") or path.get("relay_endpoint") or "")


# ---------------------------------------------------------------------------
# EVERY CHANGE OF EVERY LEG, BY NAME (#690).
#
# A phone leg carried for 22 minutes and left, and all this log held was
# `carrying_legs=3`. A count cannot say which leg came up, when it dropped or
# how long it lasted, and the router's own log is gone within the hour. The
# hub already reads every report, so it says what changed between two of them:
#
#   leg_baseline  one line per leg for a node's first report after a hub start
#   leg_change    one line per change; held_s is how long the last reading held
#   leg_flapping  the cap was reached; no line per change until it settles
#   leg_settled   where the leg ended up, and how many changes there were
#
# A CHANGE is a different state, carrying or in_bond. `from` and `to` are the
# router's word for the leg's health, so from=up to=up is a leg that is well
# and has started or stopped carrying. A round trip that moves is not a change.
#
# NO REPORT IS NOT A CHANGE. A poll that fails says nothing about any leg, and
# router_health already says answering=0. The time nobody saw is left out of
# held_s rather than credited to whatever the leg was last seen doing.
# ---------------------------------------------------------------------------

LEG_FLAP_CHANGES = 10
LEG_FLAP_WINDOW_S = 300.0
# A flapping leg has settled once the window holds this few changes. Well under
# the cap, so a leg hovering at the cap does not flap between the two lines.
LEG_FLAP_SETTLED = 2
# Two reports further apart than this had a gap between them. The same span
# after which a client is called stale.
LEG_REPORT_GAP_S = CLIENT_STALE_S
_LEG_STATES = frozenset({"up", "degraded", "probing", "down"})
_LEG_NAME_UNSAFE = re.compile(r"[^A-Za-z0-9_-]")
# What the router writes in last_error, and the fixed word each becomes. The
# text itself carries addresses and interface names, so it is matched and
# never copied. A test holds every phrase to the router's source.
LEG_REASON_PHRASES = (
    ("lost its address", "lost_address"),
    ("lost its default route", "lost_default_route"),
    ("no interface matched", "no_interface"),
    ("no matching uplink interface", "no_interface"),
    ("another leg already relays", "duplicate_relay"),
    ("awaiting transport", "awaiting_transport"),
    ("no tunnel interface", "no_tunnel"),
    ("tunnel down", "tunnel_down"),
    ("no route in table", "no_route"),
    ("missing per-path WireGuard key", "no_key"),
    ("on probation", "on_probation"),
    ("held out of bond until proven", "proving"),
    ("released to carry", "released_to_carry"),
    ("leg silent", "silent"),
    ("silent for", "silent"),
    ("not answering", "no_reply"),
    ("no reply yet", "no_reply"),
    ("probe failed", "probe_failed"),
    ("evicted", "evicted"),
)


class LegReading(NamedTuple):
    """What has to differ for a leg to have changed."""

    state: str
    carrying: int
    in_bond: int


_LEG_ABSENT = LegReading("absent", 0, 0)


class _LegTrace:
    """One leg's last reading, since when, and its recent changes."""

    def __init__(self, since: float) -> None:
        self.reading = _LEG_ABSENT
        self.since = since
        self.leased = False
        # One more than the cap is all it takes to know the cap was passed.
        self.changed_at: deque[float] = deque(maxlen=LEG_FLAP_CHANGES + 1)
        # Changes counted since the flapping began; 0 when it is not flapping.
        self.flaps = 0


class _NodeTrace:
    """One node's legs, and when it was first and last heard."""

    def __init__(self, now: float) -> None:
        self.first_at = now
        self.last_at = now
        self.legs: dict[str, _LegTrace] = {}


def _leg_log_name(row: dict) -> str:
    """The leg's own name, never the address _leg_name can fall back to."""
    name = row.get("name")
    if not isinstance(name, str) or not name:
        link = row.get("link_id")
        name = f"link-{link}" if type(link) is int else "unnamed"
    return _LEG_NAME_UNSAFE.sub("_", name)[:CLIENT_NAME_MAX]


def _leg_log_rows(status: dict) -> dict[str, dict]:
    """The rows of one report by name, without the ones it only expected.

    WIDER THAN bond_legs. A leg that loses its uplink keeps its row and loses
    its `interface`, and bond_legs drops such a row. Read that way, "down, it
    lost its address" would be logged as a leg that left.
    """
    rows = {
        _leg_log_name(leg): leg for leg in bond_legs(status) if not leg.get("missing")
    }
    paths = status.get("paths")
    for row in paths if isinstance(paths, list) else []:
        if isinstance(row, dict) and not (
            row.get("interface") or row.get("relay_endpoint")
        ):
            rows[_leg_log_name(row)] = row
    return rows


def _leg_reading(row: dict | None) -> LegReading:
    if row is None:
        return _LEG_ABSENT
    state = row.get("state")
    # carrying_legs decides, as it does for the count in router_health.
    carrying = carrying_legs([row])
    return LegReading(
        state if isinstance(state, str) and state in _LEG_STATES else "unknown",
        carrying,
        1 if row.get("in_bond", carrying == 1) is True else 0,
    )


def _leg_reason(row: dict | None, leased: bool) -> str:
    """One fixed word for why, from what the router sent. `none` if it did not say."""
    if row is None:
        return "lease_ended" if leased else "not_reported"
    if row.get("relay_state") == "bypassed":
        return "bond_standdown"
    error = row.get("last_error")
    if isinstance(error, str):
        for phrase, word in LEG_REASON_PHRASES:
            if phrase in error:
                return word
    if row.get("shed_for_latency") is True:
        return "shed_for_latency"
    if row.get("relay_state") == "heartbeat_only":
        return "no_round_trip"
    return "other" if error else "none"


def _leg_rtt(row: dict | None) -> str:
    """A measured round trip in whole ms, or `none`. Zero would be a claim."""
    rtt = (row or {}).get("rtt_ms")
    if type(rtt) not in (int, float) or not 0 < rtt < 1e6:
        return "none"
    return str(max(1, round(rtt)))


class LegLog:
    """Turns consecutive reports from a node into the lines above.

    Called under the registry lock, so it returns the lines instead of writing
    them. It must not raise: a router's report arrives here on the poll loop.
    """

    def __init__(self) -> None:
        self._nodes: dict[tuple[str, str], _NodeTrace] = {}

    def observe(self, kind: str, name: str, status: dict, now: float) -> list[str]:
        """The lines one report is worth. `now` is monotonic."""
        rows = _leg_log_rows(status)
        node = self._nodes.get((kind, name))
        if node is None:
            node = self._nodes[kind, name] = _NodeTrace(now)
            return self._baseline(node, log_value(name), status, rows, now)
        gap = now - node.last_at
        node.last_at = now
        if gap > LEG_REPORT_GAP_S:
            node.first_at += gap
            for trace in node.legs.values():
                trace.since += gap
        lines = []
        for leg in dict.fromkeys([*node.legs, *rows]):
            trace = self._trace(node, leg, rows)
            if trace is None:
                continue
            line = self._step(trace, rows.get(leg), now)
            if line:
                event, _, rest = line.partition(" ")
                lines.append(f"{event} router={log_value(name)} leg={leg} {rest}")
        return lines

    @staticmethod
    def _baseline(
        node: _NodeTrace, router: str, status: dict, rows: dict, now: float
    ) -> list[str]:
        # A relay the router expects and does not report is absent from the
        # start, which is worth a line while its state is the question.
        expected = [_leg_log_name(p) for p in bond_legs(status) if p.get("missing")]
        lines = []
        for leg in list(dict.fromkeys([*rows, *expected]))[:CLIENT_LEG_MAX]:
            row = rows.get(leg)
            trace = node.legs[leg] = _LegTrace(now)
            trace.reading = _leg_reading(row)
            trace.leased = row is not None and row.get("dynamic") is True
            lines.append(
                f"leg_baseline router={router} leg={leg} "
                f"state={trace.reading.state} carrying={trace.reading.carrying} "
                f"in_bond={trace.reading.in_bond} rtt_ms={_leg_rtt(row)} "
                f"reason={_leg_reason(row, trace.leased)}"
            )
        return lines

    @staticmethod
    def _trace(node: _NodeTrace, leg: str, rows: dict) -> _LegTrace | None:
        """This leg's trace. A new name past the limit takes the place of the
        leg that has been gone longest, or goes unlogged if none is gone."""
        if leg in node.legs:
            return node.legs[leg]
        if len(node.legs) >= CLIENT_LEG_MAX:
            gone = [name for name in node.legs if name not in rows]
            if not gone:
                return None
            del node.legs[min(gone, key=lambda name: node.legs[name].since)]
        trace = node.legs[leg] = _LegTrace(node.first_at)
        return trace

    @staticmethod
    def _step(trace: _LegTrace, row: dict | None, now: float) -> str | None:
        """Take one reading. The line it is worth, without the names, or None."""
        before, after = trace.reading, _leg_reading(row)
        held_s = round(now - trace.since)
        changed = after != before
        if changed:
            trace.reading, trace.since = after, now
            trace.changed_at.append(now)
        while trace.changed_at and now - trace.changed_at[0] > LEG_FLAP_WINDOW_S:
            trace.changed_at.popleft()
        reason = _leg_reason(row, trace.leased)
        if row is not None:
            trace.leased = row.get("dynamic") is True
        facts = (
            f"carrying={after.carrying} in_bond={after.in_bond} "
            f"rtt_ms={_leg_rtt(row)} held_s="
        )
        if trace.flaps:
            trace.flaps += changed
            if len(trace.changed_at) > LEG_FLAP_SETTLED:
                return None
            changes, trace.flaps = trace.flaps, 0
            return (
                f"leg_settled state={after.state} {facts}{round(now - trace.since)} "
                f"changes={changes} reason={reason}"
            )
        if len(trace.changed_at) > LEG_FLAP_CHANGES:
            trace.flaps = len(trace.changed_at)
            return (
                f"leg_flapping changes={trace.flaps} window_s={LEG_FLAP_WINDOW_S:.0f}"
            )
        if not changed:
            return None
        return (
            f"leg_change from={before.state} to={after.state} "
            f"{facts}{held_s} reason={reason}"
        )


def _log_leg_lines(lines: list[str]) -> None:
    for line in lines:
        log.info("%s", line)


# ---------------------------------------------------------------------------
# DID A LEG COME BACK WELL AFTER ITS PHONE WAS UPDATED (#715).
#
# Two phones get a new build one after the other, and the second may have it only
# when the first one's leg carries again. "Carries" cannot mean "in every
# reading": the router drops a slow phone leg and takes it back all day. After an
# update that went well one leg was up in 120 of 120 readings and carrying in 56,
# and it had been about the same before.
#
# THE RULE, over any whole 15 minutes: up in 95% of the readings, carrying at
# least once in every 3 minutes, bytes moved both ways, a round trip measured. The
# 15 minutes before the update are measured the same way, and a leg that carries
# in less than half as many readings as then is worse. "Carrying" is
# carrying_legs, the hub's one definition.
#
# TWO VERDICTS STOP A BUILD FOR GOOD, `worse` and `lost again`, so nothing the hub
# could not see may end in one of them:
#   - while the router does not answer, or has stood the bond down, the clock
#     stops: that time counts neither for the leg nor against it;
#   - no window crosses a gap in which the router answered nobody because nobody
#     asked. The 15 minutes start again after it;
#   - a leg that has not carried yet is `not yet`, however long that lasts. The 15
#     minutes for a verdict against it start when it first carries.
#
# IN MEMORY ONLY. After a restart the 15 minutes before an update that is already
# out are gone, and the answer is `cannot judge`, never half a history.
# ---------------------------------------------------------------------------

LEG_RULE_WINDOW_S = 900.0
LEG_RULE_UP_SHARE = 0.95
LEG_RULE_QUIET_S = 180.0
LEG_RULE_KEPT_SHARE = 0.5
# Four hours. A phone may take two to check in, so the 15 minutes before its
# update can be that old when the 15 minutes after it are over.
LEG_HISTORY_READINGS = int(4 * 3600 / POLL_INTERVAL_S)
# The router calls a slow leg `degraded`, and it carries all the same.
LEG_UP_STATES = frozenset({"up", "degraded"})
_LEG_QUERY_NAME = re.compile(r"[A-Za-z0-9_-]{1,64}")


class LegSample(NamedTuple):
    """One leg in one reading."""

    up: bool = False
    carrying: bool = False
    sent: int | None = None
    received: int | None = None
    rtt_ms: float | None = None


_LEG_NOT_THERE = LegSample()


class RouterReading(NamedTuple):
    """One poll. `legs` is None when it says nothing about any leg."""

    at: float
    legs: dict[str, LegSample] | None


class LegPoint(NamedTuple):
    """One leg in one judgeable reading, on a clock that stops while nobody can
    judge. Points of different `run`s have a gap between them."""

    run: int
    clock: float
    at: float
    resumed: bool
    sample: LegSample


def _leg_count(row: dict, field: str) -> int | None:
    """A byte counter of a row. The datapath's own where it has one: the plain
    fields stay 0 in packet mode."""
    for key in (f"link_{field}", field):
        if type(row.get(key)) is int:
            return row[key]
    return None


def _leg_sample(row: dict) -> LegSample:
    reading = _leg_reading(row)
    rtt = row.get("rtt_ms")
    return LegSample(
        reading.state in LEG_UP_STATES,
        reading.carrying == 1,
        _leg_count(row, "tx_bytes"),
        _leg_count(row, "rx_bytes"),
        float(rtt) if type(rtt) in (int, float) and 0 < rtt < 1e6 else None,
    )


class LegHistory:
    """One router's readings, and whether it answers. Used under the registry lock."""

    def __init__(self, now: float) -> None:
        self.readings: deque[RouterReading] = deque(maxlen=LEG_HISTORY_READINGS)
        self.answering_since = now
        self.last_answer: float | None = None
        # When the first of the polls failed that have failed in a row.
        self.failing_since: float | None = now

    def observe(self, status: dict | None, now: float) -> None:
        if status is None:
            if self.failing_since is None:
                self.failing_since = now
            self.readings.append(RouterReading(now, None))
            return
        if self.last_answer is None or not self.answers(now):
            self.answering_since = now
        self.last_answer, self.failing_since = now, None
        legs = None
        if status.get("bond_standdown") is not True:
            rows = list(_leg_log_rows(status).items())[:CLIENT_LEG_MAX]
            legs = {name: _leg_sample(row) for name, row in rows}
        self.readings.append(RouterReading(now, legs))

    def copy(self) -> LegHistory:
        other = LegHistory(self.answering_since)
        other.readings = self.readings.copy()
        other.last_answer = self.last_answer
        other.failing_since = self.failing_since
        return other

    def answers(self, now: float) -> bool:
        """One missed poll is not a router that is away."""
        if self.failing_since is None:
            return True
        return (
            self.last_answer is not None and now - self.last_answer <= LEG_REPORT_GAP_S
        )

    def router(self, now: float) -> dict:
        answering = self.answers(now)
        since = self.answering_since if answering else self.failing_since
        return {"answering": answering, "since": int(since)}


def _leg_points(readings: list[RouterReading], leg: str) -> list[LegPoint]:
    points: list[LegPoint] = []
    paused = False
    for reading in readings:
        if reading.legs is None:
            paused = True
            continue
        run, clock = (points[-1].run, points[-1].clock) if points else (0, 0.0)
        if points and not paused:
            step = reading.at - points[-1].at
            # A wall clock that went back measures nothing either.
            if 0 <= step <= LEG_REPORT_GAP_S:
                clock += step
            else:
                run += 1
        sample = reading.legs.get(leg, _LEG_NOT_THERE)
        points.append(LegPoint(run, clock, reading.at, paused, sample))
        paused = False
    return points


def _whole(first: LegPoint, last: LegPoint) -> bool:
    return first.run == last.run and last.clock - first.clock >= LEG_RULE_WINDOW_S


def _last_window(points: list[LegPoint]) -> list[LegPoint]:
    """The last 15 minutes, or what there is of them since the last gap."""
    start = len(points) - 1
    while (
        start > 0
        and points[start - 1].run == points[-1].run
        and not _whole(points[start], points[-1])
    ):
        start -= 1
    return points[max(start, 0) :]


def _moved(points: list[LegPoint], field: str) -> int:
    """Bytes a counter gained. A step back is a counter that started again."""
    total = 0
    for before, after in itertools.pairwise(points):
        old, new = getattr(before.sample, field), getattr(after.sample, field)
        if old is not None and new is not None and not after.resumed:
            total += max(0, new - old)
    return total


def _measure(points: list[LegPoint]) -> dict:
    """The four parts of the rule for one window, and which of them failed."""
    count = len(points)
    carried = [p.clock for p in points if p.sample.carrying]
    marks = [points[0].clock, *carried, points[-1].clock]
    quiet = max(after - before for before, after in itertools.pairwise(marks))
    rtts = sorted(p.sample.rtt_ms for p in points if p.sample.rtt_ms is not None)
    sent, received = _moved(points, "sent"), _moved(points, "received")
    up = sum(p.sample.up for p in points) / count
    passed = {
        "up": up >= LEG_RULE_UP_SHARE,
        "carrying": bool(carried) and quiet <= LEG_RULE_QUIET_S,
        "bytes": sent > 0 and received > 0,
        "round_trip": bool(rtts),
    }
    return {
        "from": int(points[0].at),
        "to": int(points[-1].at),
        "seconds": round(points[-1].clock - points[0].clock),
        "readings": count,
        "up": round(up, 3),
        "carrying": round(len(carried) / count, 3),
        "longest_quiet_s": round(quiet),
        "bytes": sent + received,
        "bytes_sent": sent,
        "bytes_received": received,
        "rtt_ms": round(rtts[len(rtts) // 2]) if rtts else None,
        "failed": [part for part, ok in passed.items() if not ok],
    }


def _keeps_up(after: dict, before: dict) -> bool:
    return after["carrying"] >= LEG_RULE_KEPT_SHARE * before["carrying"]


def _good_window(points: list[LegPoint], before: dict) -> dict | None:
    """The first whole 15 minutes that meet the rule and hold up to `before`."""
    start = 0
    for end, last in enumerate(points):
        if not _whole(points[start], last):
            if points[start].run != last.run:
                start = end
            continue
        while _whole(points[start + 1], last):
            start += 1
        window = _measure(points[start : end + 1])
        if not window["failed"] and _keeps_up(window, before):
            return window
    return None


def _lost(points: list[LegPoint]) -> bool:
    """Whether a leg that carried was quiet for too long in the last window.

    `points` starts with a reading in which it carried.
    """
    window = _last_window(points)[0].clock
    marks = [p.clock for p in points if p.sample.carrying] + [points[-1].clock]
    return any(
        after - before > LEG_RULE_QUIET_S and after > window
        for before, after in itertools.pairwise(marks)
    )


def _judge_since(points: list[LegPoint], before: dict) -> tuple[str, str]:
    """The verdict on a leg with no good window since its update, and why."""
    if not points:
        return "not yet", "no_readings_since_the_update"
    recent = [p for p in points if p.run == points[-1].run]
    if len(recent) < len(points) and not _whole(recent[0], recent[-1]):
        return "unknown", "readings_missing_since_the_update"
    first = next((n for n, p in enumerate(recent) if p.sample.carrying), None)
    if first is None:
        return "not yet", "has_not_carried"
    proving = recent[first:]
    if _lost(proving):
        return "lost again", "carried_and_stopped"
    if not _whole(proving[0], proving[-1]):
        return "not yet", "15_minutes_not_over"
    window = _measure(_last_window(proving))
    if window["failed"] and before["failed"]:
        return "not yet", "no_better_than_before"
    # A window that meets the rule and holds up to `before` is `carried`, and never
    # gets here. So this one fails where `before` did not, or meets the rule and
    # carries in less than half as many readings.
    return "worse", "not_as_good_as_before"


def _cannot_see(history: LegHistory, leg: str, now: float) -> tuple[str, str] | None:
    """The verdict when the hub does not see the leg now, or never did."""
    last = history.readings[-1] if history.readings else None
    if last is None or not history.answers(now):
        return "cannot judge", "router_does_not_answer"
    if now - last.at > LEG_REPORT_GAP_S:
        return "unknown", "hub_stopped_asking"
    if last.legs is None and history.failing_since is None:
        return "cannot judge", "bond_stood_down"
    if not any(leg in (reading.legs or ()) for reading in history.readings):
        return "unknown", "leg_never_seen"
    return None


def _nothing_to_compare(
    points: list[LegPoint], earlier: list[LegPoint]
) -> tuple[str, str]:
    """The verdict when there are no whole 15 minutes before the update."""
    if earlier and earlier[0].run > points[0].run:
        return "unknown", "readings_missing_before_the_update"
    return "cannot judge", "no_15_minutes_before_the_update"


def judge_leg(
    history: LegHistory, leg: str, before: float, since: float, now: float
) -> dict:
    """The answer to "did this leg come back well after `since`"."""
    points = _leg_points(list(history.readings), leg)
    earlier = _last_window([p for p in points if p.at <= before])
    later = [p for p in points if p.at >= since]
    whole = bool(earlier) and _whole(earlier[0], earlier[-1])
    compared = _measure(earlier) if whole else None
    after = _measure(_last_window(later)) if later else None

    if blind := _cannot_see(history, leg, now):
        verdict, why = blind
    elif compared is None:
        verdict, why = _nothing_to_compare(points, earlier)
    elif good := _good_window(later, compared):
        verdict, why, after = "carried", "met_the_rule", good
    else:
        verdict, why = _judge_since(later, compared)
    return {
        "leg": leg,
        "verdict": verdict,
        "reason": why,
        "router": history.router(now),
        "before": compared,
        "after": after,
    }


def _leg_question(request_path: str) -> tuple[str, float, float] | None:
    """(leg, before, since) of a request, or None when it makes no sense."""
    query = parse_qs(request_path.partition("?")[2])
    leg = query.get("leg", [""])[0]
    try:
        before, since = (float(query[key][0]) for key in ("before", "since"))
    except (KeyError, ValueError):
        return None
    if not _LEG_QUERY_NAME.fullmatch(leg) or not 0 <= before <= since < float("inf"):
        return None
    return leg, before, since


def serve_leg_after_update(handler: BaseHTTPRequestHandler, reg: Registry) -> None:
    question = _leg_question(handler.path)
    if question is None:
        return handler._send(
            400,
            b'{"error":"needs leg, and before <= since in Unix seconds"}',
            "application/json",
        )
    answer = reg.leg_after_update(*question)
    return handler._send(200, json.dumps(answer).encode(), "application/json")


# How long a network the repeater has left stays on the page.
LEFT_NETWORK_S = 24 * 3600.0


class FleetHistory:
    """Keep only display fields from old reports. Called under the registry lock."""

    def __init__(self, config: dict):
        self.last_seen = None
        self.legs = {}
        # When each repeater leg was last there, and which of them are networks
        # the repeater has left for another one.
        self.repeater_seen: dict[str, float] = {}
        self.left_networks: set[str] = set()
        names = config.get("leg_names")
        # What a reader calls a path that has not told us its own name.
        self.plain = names if isinstance(names, dict) else {}
        for name in config.get("expected_legs", []):
            self.legs[name] = self._cold(name)
        # Private names pin a slot to one installation. Otherwise the first
        # announcement with the matching model prefix fills it until restart.
        pins = os.environ.get("HUB_RELAY_NAMES", "").split(",")
        slots = config.get("relay_slots", [])
        self.slots = []
        for index, slot in enumerate(slots):
            name = pins[index].strip() if index < len(pins) else ""
            # Match the relay announcement grammar in zippie.dynamic.is_leg_name.
            # A bad pin must never hide a static path or another relay slot.
            if (
                re.fullmatch(r"[a-z0-9][a-z0-9-]{0,30}[a-z0-9]", name)
                and name not in self.legs
                and (name == slot or name not in slots)
            ):
                self.legs[name] = self._cold(name, slot)
            else:
                self.slots.append(slot)

    def _cold(self, name: str, slot: str | None = None) -> dict:
        """A path nobody has seen yet, under the plain name of its slot."""
        plain = self.plain.get(slot or name)
        label = {"label": plain[:128]} if isinstance(plain, str) and plain else {}
        return {"name": name, **label, "lastSeen": None}

    def _named(self, leg: dict) -> dict:
        """The router's own name for a leg is the one the app shows, so it wins.
        The plain name stands in only where the router has none to give."""
        name = _leg_name(leg)
        if leg.get("label") in (None, "", name):
            known = (self.legs.get(name) or {}).get("label")
            label = known if known and known != name else self._cold(name).get("label")
            if label:
                leg["label"] = label
        return leg

    def bind_relay(self, name: str):
        """Replace one matching cold-start slot with the observed identity."""
        if name in self.legs:
            return
        if name in self.slots:
            self.slots.remove(name)
            return
        for slot in self.slots:
            family = slot.split("-")[0]
            if name == family or name.startswith(family + "-"):
                self.slots.remove(slot)
                return

    def observe(self, status: dict, now: float, *, router: bool = True):
        """Advance observation times only for paths in this report."""
        self.last_seen = _iso(now)
        for path in bond_legs(status):
            name = _leg_name(path)
            if path.get("missing"):
                self.legs.setdefault(name, self._cold(name))
                continue
            if path.get("relay_endpoint"):
                self.bind_relay(name)
            reason = (
                path.get("withdraw_reason")
                or path.get("last_error")
                or path.get("reason")
            )
            self.legs[name] = {
                "name": name,
                "label": str(path.get("label") or name)[:128],
                "lastSeen": self.last_seen,
                "last_error": str(reason)[:512] if reason else None,
            }
        if router:
            self._observe_repeater(status, now)
            self._observe_withdrawals(status.get("withdrawn_legs"))
            self._observe_withdrawals([{"name": n} for n in idle_phones(status)])

    def _observe_repeater(self, status: dict, now: float) -> None:
        """Tell a network the repeater left from a repeater leg that failed.

        The router has one leg per station radio, and only such a leg reports
        an SSID. When one of them carries, every other one that is gone was
        left behind. That stays true when the next network fails later: then
        that one is the fault, not the one from before.
        """
        present = {
            _leg_name(leg): leg
            for leg in bond_legs(status)
            if not leg.get("missing") and not leg.get("relay_endpoint")
        }
        for name, leg in present.items():
            if leg.get("ssid") or name in self.repeater_seen:
                self.repeater_seen[name] = now
                self.left_networks.discard(name)
        here = self.repeater_seen.keys() & present.keys()
        if carrying_legs([present[name] for name in here]):
            self.left_networks |= self.repeater_seen.keys() - here

    def _observe_withdrawals(self, withdrawn):
        """A withdrawal supplies a reason without advancing lastSeen."""
        if isinstance(withdrawn, dict):
            withdrawn = [{"name": k, "reason": v} for k, v in withdrawn.items()]
        if isinstance(withdrawn, list):
            for entry in withdrawn:
                if isinstance(entry, dict) and (name := _leg_name(entry)):
                    self.bind_relay(name)
                    record = self.legs.setdefault(
                        name, {"name": name, "lastSeen": None}
                    )
                    if isinstance(entry.get("reason"), str):
                        record["last_error"] = entry["reason"]

    def _down_reason(self, node: dict) -> str:
        if node["configError"]:
            return node["configError"]
        if node["kind"] == "client":
            return "stopped reporting"
        if node["reachable"]:
            return "agent stopped"
        if node.get("bond") == "cannot_see_router":
            return "cannot see the router"
        if node.get("bond") == "down":
            return "the bond is down"
        return "not answering"

    def complete(
        self,
        node: dict,
        now: float,
        reports: dict[str, dict] | None = None,
        idle: dict[str, float] | None = None,
    ) -> dict:
        """Keep the node's poll age separate from successful observations.

        `reports` is what held phones say in the router's current document, so
        a known leg that is absent can say why. `idle` is what the router found
        on its LAN with no relay running. Neither is kept here: once the router
        stops repeating it, the row is a plain absence again.
        """
        reports = reports or {}
        idle = idle or {}
        node["lastSeen"] = self.last_seen
        node["state"] = "down" if node["unreachable"] else "reporting"
        node["reason"] = self._down_reason(node) if node["unreachable"] else None
        node["legs"] = [
            dict(
                p,
                lastSeen=self.legs.get(_leg_name(p), {}).get("lastSeen")
                if p.get("missing")
                else self.last_seen,
            )
            for p in node["legs"]
        ]
        present = {_leg_name(p) for p in node["legs"]}
        records = {slot: self._cold(slot) for slot in self.slots}
        records.update(self.legs)
        for name, record in records.items():
            if name in present:
                continue
            if name in self.left_networks:
                if now - self.repeater_seen[name] <= LEFT_NETWORK_S:
                    node["legs"].append(_left_network(record))
                continue
            if _roams(reports.get(name)):
                node["legs"].append({**record, **_choice_leg(name, "roaming")})
                continue
            # A failed poll describes the node, not a leg it has never reported.
            fallback = (
                "awaiting first report"
                if record["lastSeen"] is None
                else node["reason"] or "absent from report"
            )
            leg = {
                **record,
                "state": "down",
                "missing": True,
                "in_bond": False,
                "effective_weight": 0,
                "last_error": record.get("last_error") or fallback,
            }
            if name in reports:
                leg["leg_report"] = reports[name]
                if fault := _reported_fault(leg):
                    # The phone's own account replaces the guess, not both.
                    leg.update(relay_state=fault, last_error=None)
            node["legs"].append(leg)
        for leg in node["legs"]:
            name = _leg_name(leg)
            if (
                leg.get("missing")
                and name in idle
                and leg.get("relay_state") != "bypassed"
            ):
                # Where the phone is now outranks what it said when it stopped.
                # What it said itself stays on the row as the reason: its
                # report, or the short word of its goodbye. Never our guess.
                said = (self.legs.get(name) or {}).get("last_error")
                leg.update(
                    relay_state="on_wifi_relay_stopped",
                    idle_on_wifi_s=idle[name],
                    last_error=None if leg.get("leg_report") else said,
                )
            self._named(leg)
            # Never there, and nothing said about it: an empty slot, not a fault.
            # One that was seen and left, or that gave a reason, stays DOWN.
            if (
                leg.get("missing")
                and leg.get("lastSeen") is None
                and "leg_report" not in leg
                and "idle_on_wifi_s" not in leg
                and not (self.legs.get(name) or {}).get("last_error")
            ):
                leg["never_seen"] = True
        return node


_SAFE_ROUTER_KEY = re.compile(r"[^A-Za-z0-9_-]")
_EPOCH_CLAIM_RE = re.compile(r"^(\d{12})\.claim$")
_ROUTER_HISTORY_KEEP = 3
_EPOCH_HISTORY_KEEP = 20


def _safe_router_key(name: str) -> str:
    return _SAFE_ROUTER_KEY.sub("_", name) or "router"


def _hash_key(name: str) -> str:
    return hashlib.sha256(name.encode("utf-8")).hexdigest()[:16]


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    """Write JSON to a temp file, fsync, and atomically replace `path`.

    Readers ignore `*.tmp` files, so a half-written file is never observed.
    """
    tmp = path.parent / f"{path.name}.{os.getpid()}.{secrets.token_hex(4)}.tmp"
    data = json.dumps(payload, allow_nan=False).encode("utf-8")
    try:
        with open(tmp, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _read_json_file(path: Path) -> dict[str, Any] | None:
    """Read a JSON object from `path`, returning None on missing/tmp/corrupt."""
    if path.name.endswith(".tmp"):
        return None
    try:
        raw = path.read_bytes()
        data = read_json(raw)
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


class SharedStateStore:
    """Epoch-fenced shared state store on a RWX directory for HA hub replicas.

    A lease on a network share is vulnerable to a stalled holder waking up
    after its lease expired, and to container restarts reusing a pod name.
    Three independent guards prevent split-brain writes and stale freezes:
      1. Every process start mints a fresh `holder_id` (`<holder>-<random>`),
         so a restarted container never renews the dead process's epoch with
         a reset sequence number.
      2. Each epoch `N` is claimed once only via `O_CREAT | O_EXCL` on
         `epochs/<N:012d>.claim`, with its own `epochs/<N:012d>.lease.json`.
         The highest epoch present in `epochs/` is always the truth; a stalled
         renewal of epoch `N` can never overwrite epoch `N+1` or claim an epoch
         a second time.
      3. Each router snapshot is written to an immutable epoch-stamped file
         `routers/<router>-<epoch:012d>-<seq:012d>.json` via write-fsync-rename,
         and `read_router_state_versioned` always selects the highest intact
         `(epoch, seq)` file, ignoring `*.tmp` and truncated JSON.

    Wall-clock skew: the leader renews every `POLL_INTERVAL_S` (5 s) against a
    `POLLER_LEASE_TTL_S` (15 s) lease, leaving a 10 s margin. NTP-synced nodes
    with < 2 s skew will not spuriously take over; if skew exceeds 10 s, the
    standby claims `epoch + 1` via `O_EXCL` and the old holder is fenced cleanly.

    The share is an assist, not a single point of failure: I/O errors are caught,
    logged on state transitions, and surfaced via `.available`, never crashing
    startup or blocking HTTP requests.
    """

    def __init__(
        self,
        root: Path | str,
        *,
        holder: str,
        lease_ttl_s: float | None = None,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self.root = Path(root)
        self.holder = holder
        # Unique per process start so a restarted container in the same pod
        # never renews the previous process's epoch with a reset _seq.
        self.holder_id = f"{holder}-{secrets.token_hex(6)}"
        # Resolve default TTL from current POLL_INTERVAL_S at construction time
        # (15 s in production) without touching the filesystem in __init__.
        self.lease_ttl_s = 3 * POLL_INTERVAL_S if lease_ttl_s is None else lease_ttl_s
        self._clock: Callable[[], float] = clock if clock is not None else time.time
        self._epochs_dir = self.root / "epochs"
        self._routers_dir = self.root / "routers"
        self._clients_dir = self.root / "clients"
        self._witness_dir = self.root / "witness"
        self._seq_lock = threading.Lock()
        self._seq = 0
        self._avail_lock = threading.Lock()
        self._available = True

    @property
    def available(self) -> bool:
        with self._avail_lock:
            return self._available

    def _mark_available(self) -> None:
        with self._avail_lock:
            was = self._available
            self._available = True
        if not was:
            log.info("shared_state=ok root=%s", log_value(str(self.root)))

    def _mark_unavailable(self, exc: BaseException) -> None:
        with self._avail_lock:
            was = self._available
            self._available = False
        if was:
            log.warning(
                "shared_state=unavailable root=%s error=%s",
                log_value(str(self.root)),
                exc,
            )

    def _ensure_dirs(self) -> None:
        for d in (
            self.root,
            self._epochs_dir,
            self._routers_dir,
            self._clients_dir,
            self._witness_dir,
        ):
            d.mkdir(parents=True, exist_ok=True)

    def _highest_epoch(self) -> int:
        highest = 0
        for entry in self._epochs_dir.iterdir():
            m = _EPOCH_CLAIM_RE.match(entry.name)
            if m:
                n = int(m.group(1))
                if n > highest:
                    highest = n
        return highest

    def _epoch_claim_path(self, epoch: int) -> Path:
        return self._epochs_dir / f"{epoch:012d}.claim"

    def _epoch_lease_path(self, epoch: int) -> Path:
        return self._epochs_dir / f"{epoch:012d}.lease.json"

    def _read_epoch_lease(self, epoch: int) -> dict[str, Any] | None:
        data = _read_json_file(self._epoch_lease_path(epoch))
        if (
            data is None
            or not isinstance(data.get("holder"), str)
            or type(data.get("epoch")) is not int
            or data["epoch"] != epoch
            or type(data.get("expires_at")) not in (int, float)
        ):
            return None
        return data

    def _epoch_claimed_at(self, epoch: int) -> float | None:
        path = self._epoch_claim_path(epoch)
        try:
            lines = path.read_text(encoding="utf-8").splitlines()
            if len(lines) >= 2:
                return float(lines[1])
            return path.stat().st_mtime
        except (OSError, ValueError):
            try:
                return path.stat().st_mtime
            except OSError:
                return None

    def _claim_epoch(self, epoch: int, now: float) -> bool:
        claim_path = self._epoch_claim_path(epoch)
        try:
            fd = os.open(claim_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except FileExistsError:
            return False
        try:
            os.write(fd, f"{self.holder_id}\n{now}\n".encode("utf-8"))
            os.fsync(fd)
        finally:
            os.close(fd)
        _atomic_write_json(
            self._epoch_lease_path(epoch),
            {
                "holder": self.holder_id,
                "epoch": epoch,
                "expires_at": now + self.lease_ttl_s,
            },
        )
        self._prune_epoch_files(epoch)
        return True

    def _prune_epoch_files(self, highest: int) -> None:
        cutoff = highest - _EPOCH_HISTORY_KEEP
        if cutoff <= 0:
            return
        try:
            for entry in self._epochs_dir.iterdir():
                m = _EPOCH_CLAIM_RE.match(entry.name)
                if m:
                    n = int(m.group(1))
                    if n <= cutoff:
                        try:
                            entry.unlink(missing_ok=True)
                            self._epoch_lease_path(n).unlink(missing_ok=True)
                        except OSError:
                            pass
        except OSError:
            pass

    def try_acquire_or_renew(self) -> int | None:
        """Acquire or renew the poller lease; returns active epoch or None."""
        try:
            self._ensure_dirs()
            now = self._clock()
            highest = self._highest_epoch()
            if highest == 0:
                if self._claim_epoch(1, now):
                    self._mark_available()
                    return 1 if self.holds_epoch(1) else None
                self._mark_available()
                return None

            lease = self._read_epoch_lease(highest)
            if lease is not None:
                if lease["holder"] == self.holder_id and lease["expires_at"] > now:
                    _atomic_write_json(
                        self._epoch_lease_path(highest),
                        {
                            "holder": self.holder_id,
                            "epoch": highest,
                            "expires_at": now + self.lease_ttl_s,
                        },
                    )
                    self._mark_available()
                    # Re-check after write: if another holder claimed highest+1
                    # while we stalled, we no longer hold the active epoch.
                    return highest if self.holds_epoch(highest) else None
                if lease["expires_at"] > now:
                    self._mark_available()
                    return None
                next_epoch = highest + 1
                if self._claim_epoch(next_epoch, now):
                    self._mark_available()
                    return next_epoch if self.holds_epoch(next_epoch) else None
                self._mark_available()
                return None

            # Claim file exists without lease file (creator in-flight or crashed).
            claimed_at = self._epoch_claimed_at(highest)
            if claimed_at is not None and now - claimed_at <= self.lease_ttl_s:
                self._mark_available()
                return None
            next_epoch = highest + 1
            if self._claim_epoch(next_epoch, now):
                self._mark_available()
                return next_epoch if self.holds_epoch(next_epoch) else None
            self._mark_available()
            return None
        except OSError as exc:
            self._mark_unavailable(exc)
            return None

    def holds_epoch(self, epoch: int) -> bool:
        """True iff `epoch` is the highest epoch and owned unexpired by this holder."""
        try:
            highest = self._highest_epoch()
        except OSError as exc:
            self._mark_unavailable(exc)
            return False
        if highest != epoch:
            return False
        lease = self._read_epoch_lease(epoch)
        if lease is None:
            return False
        return (
            lease["holder"] == self.holder_id
            and lease["epoch"] == epoch
            and lease["expires_at"] > self._clock()
        )

    def write_router_state_status(
        self, epoch: int, name: str, entry: dict[str, Any]
    ) -> tuple[str, tuple[int, int] | None]:
        """Persist router poll outcome under `epoch`.

        Returns `(status, version)`:
          ("written", (epoch, seq)) - committed atomically to the share
          ("stale", None)           - another holder holds a newer epoch or lease expired (fenced)
          ("io_error", None)        - share is unavailable; caller should still keep local state
        """
        try:
            highest = self._highest_epoch()
        except OSError as exc:
            self._mark_unavailable(exc)
            return "io_error", None
        if highest != epoch:
            return "stale", None
        lease = self._read_epoch_lease(epoch)
        if (
            lease is None
            or lease["holder"] != self.holder_id
            or lease["expires_at"] <= self._clock()
        ):
            return "stale", None
        with self._seq_lock:
            self._seq += 1
            seq = self._seq
        safe = _safe_router_key(name)
        target = self._routers_dir / f"{safe}-{epoch:012d}-{seq:012d}.json"
        payload = {
            "router": name,
            "epoch": epoch,
            "seq": seq,
            "holder": self.holder_id,
            "entry": entry,
        }
        try:
            self._routers_dir.mkdir(parents=True, exist_ok=True)
            _atomic_write_json(target, payload)
        except OSError as exc:
            self._mark_unavailable(exc)
            return "io_error", None
        self._mark_available()
        self._prune_router_files(safe)
        return "written", (epoch, seq)

    def write_router_state(self, epoch: int, name: str, entry: dict[str, Any]) -> bool:
        """Persist router poll outcome under `epoch`; False if stale or I/O failed."""
        status, _ = self.write_router_state_status(epoch, name, entry)
        return status == "written"

    def _prune_router_files(self, safe: str) -> None:
        valid: list[tuple[int, int, Path]] = []
        try:
            candidates = list(self._routers_dir.glob(f"{safe}-*.json"))
        except OSError:
            return
        for path in candidates:
            data = _read_json_file(path)
            if (
                data is not None
                and type(data.get("epoch")) is int
                and type(data.get("seq")) is int
            ):
                valid.append((data["epoch"], data["seq"], path))
        valid.sort(key=lambda item: (item[0], item[1]), reverse=True)
        for _, _, old_path in valid[_ROUTER_HISTORY_KEEP:]:
            try:
                old_path.unlink(missing_ok=True)
            except OSError:
                pass

    def read_router_state_versioned(
        self, name: str
    ) -> tuple[tuple[int, int], dict[str, Any]] | None:
        """Return `((epoch, seq), entry)` for the highest intact file, or None."""
        safe = _safe_router_key(name)
        try:
            candidates = list(self._routers_dir.glob(f"{safe}-*.json"))
        except OSError as exc:
            self._mark_unavailable(exc)
            return None
        best_key: tuple[int, int] | None = None
        best_entry: dict[str, Any] | None = None
        for path in candidates:
            data = _read_json_file(path)
            if data is None:
                continue
            epoch = data.get("epoch")
            seq = data.get("seq")
            entry = data.get("entry")
            if (
                type(epoch) is not int
                or type(seq) is not int
                or not isinstance(entry, dict)
            ):
                continue
            key = (epoch, seq)
            if best_key is None or key > best_key:
                best_key = key
                best_entry = entry
        if best_key is None or best_entry is None:
            return None
        return best_key, best_entry

    def read_router_state(self, name: str) -> dict[str, Any] | None:
        """Return the highest intact `(epoch, seq)` entry for `name`, or None."""
        res = self.read_router_state_versioned(name)
        return res[1] if res is not None else None

    def write_client(self, name: str, record: dict[str, Any]) -> bool:
        """Atomically persist one client push record. Returns True on success."""
        try:
            self._clients_dir.mkdir(parents=True, exist_ok=True)
            target = self._clients_dir / f"{_hash_key(name)}.json"
            _atomic_write_json(target, {"name": name, "record": record})
            self._mark_available()
            return True
        except OSError as exc:
            self._mark_unavailable(exc)
            return False

    def read_clients(self) -> dict[str, dict[str, Any]]:
        """Read all intact client push records, ignoring `.tmp` and corrupt files."""
        out: dict[str, dict[str, Any]] = {}
        try:
            candidates = list(self._clients_dir.glob("*.json"))
        except OSError as exc:
            self._mark_unavailable(exc)
            return out
        for path in candidates:
            data = _read_json_file(path)
            if data is None:
                continue
            name = data.get("name")
            record = data.get("record")
            if (
                isinstance(name, str)
                and isinstance(record, dict)
                and type(record.get("at")) in (int, float)
            ):
                out[name] = record
        return out

    def write_home_witness(
        self, router: str, received: int, sent: int, at_wall: float
    ) -> bool:
        """Atomically persist one home-witness reading. Returns True on success."""
        try:
            self._witness_dir.mkdir(parents=True, exist_ok=True)
            target = self._witness_dir / f"{_hash_key(router)}.json"
            _atomic_write_json(
                target,
                {
                    "router": router,
                    "received": received,
                    "sent": sent,
                    "at_wall": at_wall,
                },
            )
            self._mark_available()
            return True
        except OSError as exc:
            self._mark_unavailable(exc)
            return False

    def read_home_witness(self, router: str) -> dict[str, Any] | None:
        """Read one intact home-witness reading, or None."""
        data = _read_json_file(self._witness_dir / f"{_hash_key(router)}.json")
        if (
            data is None
            or type(data.get("received")) is not int
            or type(data.get("sent")) is not int
            or type(data.get("at_wall")) not in (int, float)
        ):
            return None
        return data


class Registry:
    """Every node the hub knows about, and when it last spoke."""

    def __init__(
        self,
        routers: list[dict],
        *,
        state_store: SharedStateStore | None = None,
    ) -> None:
        self._lock = threading.Lock()
        self.state_store = state_store
        self._routers = {r["name"]: r for r in routers}
        self._history = {
            ("router", name): FleetHistory(cfg) for name, cfg in self._routers.items()
        }
        self._router_state: dict[str, dict] = {}
        self._router_version: dict[str, tuple[int, int]] = {}
        self._pending_router_writes: dict[str, tuple[int, dict[str, Any]]] = {}
        self._home_witness: dict[str, dict[str, Any]] = {}
        self._clients: dict[str, dict] = {}
        self._dirty_clients: set[str] = set()
        self._dirty_witness: set[str] = set()
        self._sync_wakeup = threading.Event()
        self._sync_thread_started = False
        self._sync_started_mono: float | None = None
        self._last_sync_ok_mono: float | None = None
        self._active_lease_epoch: int | None = None
        self._hang_logged = False
        self._live_at = float("-inf")
        self._leg_log = LegLog()
        started = time.time()
        self._leg_history = {name: LegHistory(started) for name in self._routers}
        self.series_cache = SeriesCache()
        self.live_reads = threading.BoundedSemaphore(LIVE_READS_MAX)

    def ready(self) -> bool:
        """True when this replica can serve traffic.

        The shared store is an assist, not a readiness gate: if the share drops
        out, both replicas keep serving from memory and polling locally.
        """
        return True

    def start_store_sync(self, stop: threading.Event) -> None:
        """Ensure the single background share-sync thread is running."""
        if self.state_store is None:
            return
        with self._lock:
            if self._sync_thread_started:
                return
            self._sync_thread_started = True
            self._sync_started_mono = time.monotonic()
        threading.Thread(
            target=_sync_shared_state_loop, args=(self, stop), daemon=True
        ).start()

    def poller_lease_state(self) -> tuple[int | None, bool]:
        """In-memory `(lease_epoch, degraded)` for poll_routers; never blocks on I/O."""
        store = self.state_store
        if store is None:
            return None, False
        now_mono = time.monotonic()
        with self._lock:
            epoch = self._active_lease_epoch
            last_ok = self._last_sync_ok_mono
            started = self._sync_started_mono
            started_thread = self._sync_thread_started
        hung = False
        if started_thread:
            ref = last_ok if last_ok is not None else started
            if ref is not None and (now_mono - ref) > store.lease_ttl_s:
                hung = True
        degraded = (not store.available) or hung
        with self._lock:
            if hung and not self._hang_logged:
                self._hang_logged = True
                log.warning(
                    "shared_state=degraded reason=sync_stalled root=%s",
                    log_value(str(store.root)),
                )
            elif not hung and self._hang_logged:
                self._hang_logged = False
                log.info("shared_state=ok reason=sync_resumed")
        if degraded:
            return None, True
        return epoch, False

    def shared_state_degraded(self) -> bool:
        """True when a shared state store is configured but unavailable or hung."""
        if self.state_store is None:
            return False
        _, degraded = self.poller_lease_state()
        return degraded

    def sync_store_round(self) -> None:
        """One full background round: renew lease, flush writes, pull newer state.

        Called ONLY by `_sync_shared_state_loop` so neither HTTP requests nor
        `poll_routers` ever block on a hanging network share.
        """
        store = self.state_store
        if store is None:
            return
        epoch = store.try_acquire_or_renew()
        with self._lock:
            self._active_lease_epoch = epoch
        self.sync_from_store()
        if store.available:
            with self._lock:
                self._last_sync_ok_mono = time.monotonic()

    def sync_from_store(self) -> None:
        """Flush pending local writes and pull newer state from the RWX store.

        Runs on background threads only, never on HTTP request handlers.
        Router entries are accepted only when `(epoch, seq)` strictly advances
        so a slow reader can never regress in-memory state or double-observe.
        """
        store = self.state_store
        if store is None:
            return
        # 1. Flush pending router, client, and home-witness writes to the share.
        with self._lock:
            pending_routers = list(self._pending_router_writes.items())
            dirty_clients = [
                (name, dict(self._clients[name]))
                for name in self._dirty_clients
                if name in self._clients
            ]
            dirty_witness = [
                (router, dict(self._home_witness[router]))
                for router in self._dirty_witness
                if router in self._home_witness
            ]
        for name, (w_epoch, entry) in pending_routers:
            outcome, ver = store.write_router_state_status(w_epoch, name, entry)
            with self._lock:
                cur_pending = self._pending_router_writes.get(name)
                if cur_pending is not None and cur_pending[1] is entry:
                    if outcome in ("written", "stale"):
                        self._pending_router_writes.pop(name, None)
                if outcome == "written" and ver is not None:
                    cur_ver = self._router_version.get(name)
                    if cur_ver is None or ver > cur_ver:
                        self._router_version[name] = ver
        flushed_clients: list[tuple[str, float]] = []
        for name, rec in dirty_clients:
            if store.write_client(name, rec):
                flushed_clients.append((name, rec["at"]))
        flushed_witness: list[tuple[str, float]] = []
        for router, w in dirty_witness:
            at_wall = w.get("at_wall")
            if at_wall is not None and store.write_home_witness(
                router, w["received"], w["sent"], at_wall
            ):
                flushed_witness.append((router, at_wall))
        if flushed_clients or flushed_witness:
            with self._lock:
                for name, at in flushed_clients:
                    cur = self._clients.get(name)
                    if cur is not None and cur["at"] == at:
                        self._dirty_clients.discard(name)
                for router, at_wall in flushed_witness:
                    cur_w = self._home_witness.get(router)
                    if cur_w is not None and cur_w.get("at_wall") == at_wall:
                        self._dirty_witness.discard(router)

        # 2. Pull router, client, and home-witness snapshots from the share.
        router_entries = {
            name: store.read_router_state_versioned(name) for name in self._routers
        }
        client_records = store.read_clients()
        witness_records = {
            name: store.read_home_witness(name) for name in self._routers
        }
        now_wall = store._clock()
        now_mono = time.monotonic()
        with self._lock:
            for name, versioned in router_entries.items():
                if versioned is None:
                    continue
                ver, entry = versioned
                cur_ver = self._router_version.get(name)
                if cur_ver is not None and ver <= cur_ver:
                    continue
                self._router_version[name] = ver
                prev = self._router_state.get(name)
                self._router_state[name] = entry
                if prev is None or (
                    prev is not entry and prev.get("at") != entry.get("at")
                ):
                    status = entry.get("status")
                    at = entry.get("at", now_wall)
                    if name in self._leg_history:
                        self._leg_history[name].observe(status, at)
                    if status is not None and name in self._routers:
                        self._history["router", name].observe(status, at)
            for name, rec in client_records.items():
                if name not in self._clients and len(self._clients) >= CLIENT_MAX:
                    continue
                cur = self._clients.get(name)
                if cur is None or rec["at"] > cur["at"]:
                    self._clients[name] = dict(rec)
                    status = rec.get("status")
                    if isinstance(status, dict):
                        history = self._history.get(("client", name)) or FleetHistory(
                            {}
                        )
                        history.observe(status, rec["at"], router=False)
                        self._history["client", name] = history
            for name, witness in witness_records.items():
                if witness is None:
                    continue
                age = max(0.0, now_wall - witness["at_wall"])
                at_mono = now_mono - age
                cur_w = self._home_witness.get(name)
                if cur_w is None or at_mono > cur_w["at"]:
                    self._home_witness[name] = {
                        "received": witness["received"],
                        "sent": witness["sent"],
                        "at": at_mono,
                        "at_wall": witness["at_wall"],
                    }

    def live_wait_s(self) -> float:
        """Seconds to wait for a live fetch; 0 means go, and the slot is claimed."""
        with self._lock:
            now = time.monotonic()
            wait = self._live_at + LIVE_MIN_INTERVAL_S - now
            if wait <= 0:
                self._live_at = now
                return 0.0
            return wait

    def note_router(
        self,
        name: str,
        status: dict | None,
        *,
        reachable: bool | None = None,
        config_error: str | None = None,
        lease_epoch: int | None = None,
    ) -> bool:
        """Record one poll cycle's outcome for one router.

        `reachable` DEFAULTS FROM `status`, not from a bare False, so every
        existing caller that only ever passed a status keeps its old meaning
        exactly: a document means something answered, None means nothing was
        confirmed. Callers added for #17 pass it explicitly, because a
        config-error cycle has a status of None for a reason unrelated to
        whether anything on the wire ever refused or timed out.
        """
        if reachable is None:
            reachable = status is not None
        now = self.state_store._clock() if self.state_store is not None else time.time()
        entry = {
            "status": status,
            "at": now,
            "reachable": reachable,
            "config_error": config_error,
        }
        written_ver: tuple[int, int] | None = None
        queue_async = False
        if self.state_store is not None and lease_epoch is not None:
            with self._lock:
                async_mode = self._sync_thread_started
            if async_mode:
                queue_async = True
            else:
                outcome, written_ver = self.state_store.write_router_state_status(
                    lease_epoch, name, entry
                )
                if outcome == "stale":
                    return False
                # On "io_error", fall through and keep the fresh poll in memory so
                # the hub keeps serving even when the share is unavailable.
        leg_lines = []
        with self._lock:
            if name in self._leg_history:
                self._leg_history[name].observe(status, now)
            if status is not None and name in self._routers:
                self._history["router", name].observe(status, now)
                leg_lines = self._leg_log.observe(
                    "router", name, status, time.monotonic()
                )
            self._router_state[name] = entry
            if written_ver is not None:
                cur_ver = self._router_version.get(name)
                if cur_ver is None or written_ver > cur_ver:
                    self._router_version[name] = written_ver
            if queue_async and lease_epoch is not None:
                self._pending_router_writes[name] = (lease_epoch, entry)
        if queue_async:
            self._sync_wakeup.set()
        _log_leg_lines(leg_lines)
        return True

    def leg_after_update(self, leg: str, before: float, since: float) -> dict | None:
        """judge_leg for the primary router, or None when there is no router.

        A copy is judged, so the poll loop does not wait for it.
        """
        with self._lock:
            history = next(iter(self._leg_history.values()), None)
            if history is None:
                return None
            history = history.copy()
            now = time.time()
        return judge_leg(history, leg, before, since, now)

    def router_sample(
        self, name: str
    ) -> tuple[dict | None, float | None, bool | None, str | None]:
        """The poller's last word on one router:
        (status, when it was checked, reachable, config_error).

        FOUR OUTCOMES NOW, NOT THREE, AND THEY ARE NOT THE SAME FACT:
          (None, None, None, None)     never polled - the hub has not asked yet
          (None, at, False, reason)    the hub's OWN config is unusable (#17) -
                                        nothing was dialled this cycle at all
          (None, at, reachable, None)  polled at `at` and it FAILED; `reachable`
                                        says whether anything answered even to
                                        refuse - see host_answered
          (status, at, True, None)     polled at `at` and it answered

        Collapsing the first two into "no data" is exactly how a hub that has
        been up for two seconds reports a healthy router as dead. Collapsing
        the second and third is exactly #17: a bad address and a genuinely
        gone router both produce a failed poll, and only `config_error` says
        which.
        """
        with self._lock:
            seen = self._router_state.get(name)
        if seen is None:
            return None, None, None, None
        return (
            seen["status"],
            seen["at"],
            seen.get("reachable"),
            seen.get("config_error"),
        )

    def note_client(self, name: str, payload: dict) -> bool:
        """Record a report. False when client or leg capacity would be exceeded."""
        now = time.time()
        resumed = None
        with self._lock:
            if name not in self._clients and len(self._clients) >= CLIENT_MAX:
                return False
            history = self._history.get(("client", name)) or FleetHistory({})
            # An authenticated client can rotate names across many small
            # reports. Bound retained identities as well as each HTTP body.
            legs = bond_legs(payload)
            names = {_leg_name(path) for path in legs}
            if (
                len(legs) > CLIENT_LEG_MAX
                or any(len(n) > 128 for n in names)
                or len(names | history.legs.keys()) > CLIENT_LEG_MAX
            ):
                return False
            history.observe(payload, now, router=False)
            self._history["client", name] = history
            heard = self._clients.get(name)
            if heard is not None and (
                heard.get("stale") or now - heard["at"] > CLIENT_STALE_S
            ):
                # The silence ends with this report, so it is said once, here.
                # That holds for a silence the poll loop already named and for
                # one that ended between two polls, before it could. The legs
                # below are still compared with their last known reading: no
                # report is not a change.
                resumed = (
                    f"client_reported client={log_value(name)} "
                    f"silent_s={round(now - heard['at'])}"
                )
            # A new record, so the mark a stale client carried is gone with it.
            record = {
                "status": payload,
                "at": now,
                "label": payload.get("label") or name,
            }
            self._clients[name] = record
            if self.state_store is not None:
                self._dirty_clients.add(name)
            leg_lines = self._leg_log.observe("client", name, payload, time.monotonic())
        if self.state_store is not None:
            self._sync_wakeup.set()
        if resumed is not None:
            log.info("%s", resumed)
        _log_leg_lines(leg_lines)
        return True

    def stale_client_lines(self) -> list[str]:
        """One line for each client that has gone silent since the last call.

        ON THE POLL LOOP, not in snapshot: snapshot runs only when somebody
        opens the page, so a check there would never see a phone nobody is
        looking at. It uses the same span and edge as the page, and `at` is the
        wall clock note_client stamped. Each client is said once: the mark lives on
        its record, and a report replaces that record.
        """
        lines = []
        with self._lock:
            now = time.time()
            for name, seen in self._clients.items():
                if seen.get("stale") or now - seen["at"] <= CLIENT_STALE_S:
                    continue
                seen["stale"] = True
                lines.append(
                    f"client_stale client={log_value(name)} "
                    f"last_heard_s={round(now - seen['at'])}"
                )
        return lines

    def note_home_witness(
        self,
        router: str,
        *,
        received: int,
        sent: int = 0,
        now: float | None = None,
    ) -> bool:
        """Record a fresh home-end traffic witness for one router (#707).

        Only `received` decides whether home hears the router; `sent` is kept
        for diagnostics and never counts as proof the bond carries.
        """
        if (
            not isinstance(router, str)
            or not 1 <= len(router) <= CLIENT_NAME_MAX
            or not _non_negative_int(received)
            or not _non_negative_int(sent)
        ):
            return False
        # MONOTONIC: with the wall clock, a correction backwards would keep a
        # witness that stopped long ago fresh until the clock caught up.
        at = time.monotonic() if now is None else now
        with self._lock:
            if (
                router not in self._home_witness
                and router not in self._routers
                and len(self._home_witness) >= CLIENT_MAX
            ):
                return False
            self._home_witness[router] = {
                "received": received,
                "sent": sent,
                "at": at,
                "at_wall": (
                    self.state_store._clock()
                    if self.state_store is not None
                    else time.time()
                ),
            }
            if self.state_store is not None:
                self._dirty_witness.add(router)
        if self.state_store is not None:
            self._sync_wakeup.set()
        return True

    def _home_receiving_unlocked(self, router: str, now: float) -> bool | None:
        seen = self._home_witness.get(router)
        if seen is None or now - seen["at"] > HOME_WITNESS_STALE_S:
            return None
        return seen["received"] > 0

    def home_receiving(self, router: str, now: float | None = None) -> bool | None:
        """True when a fresh home witness received packets from `router`,
        False when a fresh witness received none, None when missing or stale."""
        current = time.monotonic() if now is None else now
        with self._lock:
            return self._home_receiving_unlocked(router, current)

    def snapshot(self) -> list[dict]:
        out = []
        with self._lock:
            now = (
                self.state_store._clock()
                if self.state_store is not None
                else time.time()
            )
            for name, cfg in self._routers.items():
                node = self._node(
                    name,
                    cfg.get("label") or name,
                    "router",
                    self._router_state.get(name),
                    now,
                    home_receiving=self._home_receiving_unlocked(
                        name, time.monotonic()
                    ),
                )
                status = (self._router_state.get(name) or {}).get("status")
                out.append(
                    self._history["router", name].complete(
                        node, now, withdrawn_reports(status), idle_phones(status)
                    )
                )
            for name, seen in self._clients.items():
                if now - seen["at"] > CLIENT_STALE_S:
                    seen["status"] = None
                node = self._node(name, seen["label"], "client", seen, now)
                out.append(self._history["client", name].complete(node, now))
        return out

    @staticmethod
    def _node(
        name: str,
        label: str,
        kind: str,
        seen: dict | None,
        now: float,
        *,
        home_receiving: bool | None = None,
    ) -> dict:
        if not seen or seen.get("status") is None:
            # UNREACHABLE IS A STATE, not an absence. Omitting the node would
            # make a dead router look like a router nobody added.
            #
            # staleMs IS NOT ALWAYS None HERE (#17). It used to be, always -
            # which is its own small dishonesty: a router the poller has been
            # checking every five seconds for an hour read exactly the same as
            # one that has NEVER been asked, both as "never". If the poller has
            # actually run, `seen` carries WHEN, and that is what a reader
            # should see; "never" is now reserved for the case that is
            # literally true - nothing has been asked yet.
            node = {
                "name": name,
                "label": label,
                "kind": kind,
                "unreachable": True,
                "legs": [],
                "carrying": 0,
                "degraded": False,
                "staleMs": None if not seen else int((now - seen["at"]) * 1000),
                # EXPLICIT, NEVER INFERRED - the same rule #272 applies to
                # the logged health values beside these, applied to the page
                # a human actually reads. `reachable` says whether anything
                # ever answered, even a refusal; `configError` says the hub
                # never had an address worth trying. Both default honestly
                # when `seen` is entirely absent: nothing is known yet.
                "reachable": bool(seen.get("reachable")) if seen else False,
                "configError": (seen or {}).get("config_error"),
            }
            if kind == "router":
                node["bond"] = (
                    "unknown"
                    if not seen
                    else bond_verdict(
                        None,
                        bool(seen.get("reachable")),
                        bool(seen.get("config_error")),
                        home_receiving,
                    )
                )
            return node
        status = seen["status"]
        # SHARED WITH THE LOGGED READING, not restated here. What the page
        # calls carrying and what the health line calls carrying_legs have to be the same
        # count, or the graph and the page-out disagree about whether the car
        # is online and the graph is the one everybody believes.
        legs = bond_legs(status)
        carrying = carrying_legs(legs)
        node = {
            "name": name,
            "label": label,
            "kind": kind,
            "unreachable": False,
            "legs": legs,
            "carrying": carrying,
            "degraded": any(p.get("state") == "degraded" for p in legs),
            "staleMs": int((now - seen["at"]) * 1000),
            "reachable": bool(seen.get("reachable", True)),
            "configError": seen.get("config_error"),
        }
        if kind == "router":
            node["bond"] = "carrying" if carrying > 0 else "down"
        return node


# ---------------------------------------------------------------------------
# WHERE THE ROUTER'S ADDRESS COMES FROM, AND HOW A BAD ONE IS TOLD APART FROM
# A GENUINELY DEAD ROUTER (#17).
#
# THE INCIDENT. hub.json shipped `"status_url": "http://192.0.2.30:8787/..."`.
# 192.0.2.0/24 is RFC 5737 documentation space - it is guaranteed by standard
# to never answer - so every poll timed out, /api/nodes read "not answering /
# never" forever, and the operator's own phone was proving the router fine over
# the same tailnet the hub could have used. This is the THIRD time a scrub has
# replaced a real runtime value with a reserved-range placeholder that fails
# silently: first a WireGuard key, then the home endpoint (`.invalid`, which
# would have killed the bond the moment the router left the house), now this.
# `scripts/deploy-openwrt.sh` refuses reserved values reaching the router's own
# config; nothing did the same for the hub's.
#
# THE ADDRESS IS LEARNED, NOT COMMITTED. The router is portable - its address
# changes every time it moves - so a literal in this public manifest is wrong
# on two counts: it can never be current, and it would have to be scrubbed
# before commit, reintroducing exactly the class of bug above. This file's own
# design already states the right source: "a router sits on the tailnet at a
# known name" (see the module docstring). zippie-hub.yaml therefore ships a
# `${VAR}` reference, never a value - resolved here, per process, from an
# environment variable populated from a Secret the operator sets out of band,
# the same pattern ZIPPIE_HUB_TOKEN already uses. DNS over the tailnet is
# re-resolved on every poll (urllib resolves the hostname fresh each request),
# so the router moving never requires a redeploy - only MagicDNS has to know
# where it is, which is the whole point of a tailnet.
#
# THE SECOND FAILURE IS THE ONE THAT MATTERS MORE. Even with a learned address,
# a hub that only ever reports "not answering" cannot tell "this router is
# gone" from "I was never able to ask it a real question" - a bad substitution,
# an unset Secret, a typo that happens to parse as a URL. Both looked
# identical. So the check below runs BEFORE any network attempt, on the
# CONFIGURATION alone, and its answer is carried as its own explicit field
# everywhere a poll outcome is - the Registry, /api/nodes, /api/status, and a
# fourth logged health value beside the three #272 added - rather than folded into
# the same "unreachable" bucket a truly silent router produces.

_ENV_REF = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")


def expand_env_refs(text: str) -> tuple[str, str | None]:
    """Substitute every `${VAR}` in `text` from the environment.

    ALL OR NOTHING. A URL half-built from a missing variable - the literal
    string `http://${TRAVEL_ROUTER_HOST}:8787/...` dialled as-is - fails a DNS
    lookup exactly like a genuinely absent router, which is the same
    indistinguishable failure this whole section exists to end. So a missing or
    blank variable is refused here, with a reason, rather than handed to
    urllib to fail less legibly two functions later.
    """
    names = sorted({m.group(1) for m in _ENV_REF.finditer(text)})
    missing = [n for n in names if not os.environ.get(n, "").strip()]
    if missing:
        return text, f"environment variable(s) not set: {', '.join(missing)}"
    return _ENV_REF.sub(lambda m: os.environ[m.group(1)], text), None


# RESERVED BY RFC, WHICH IS WHY THIS LIST IS NOT ARBITRARY - the identical
# principle scripts/deploy-openwrt.sh applies to the router's own config,
# applied here to the hub's. Every one of these is guaranteed by standard to
# never be a real, resolvable, dialable value, so finding one in a fully
# expanded status_url is proof of a scrub that was never substituted, not
# evidence of a router that happens to be unreachable today.
_RESERVED_HOST = re.compile(
    r"""
    \.(?:invalid|example|test|localhost)(?![A-Za-z0-9-])   # RFC 2606 / 6761
  | \b192\.0\.2\.|\b198\.51\.100\.|\b203\.0\.113\.          # RFC 5737 TEST-NET
  | \b2001:0?db8                                            # RFC 3849
    """,
    re.VERBOSE | re.IGNORECASE,
)


def router_config_error(status_url: str) -> str | None:
    """Why the hub can never usably poll `status_url`, or None if it might.

    CHECKED FROM CONFIGURATION, NEVER FROM A POLL OUTCOME. This is the one
    fact a five-second poll timeout cannot produce on its own: a reserved or
    unresolved address is *provably* dead before a single packet is sent, so
    saying so does not have to wait on the network - and must not, because the
    network's answer to a doomed address is a timeout, which is the exact
    shape a genuinely islanded router also produces.
    """
    if not status_url or not status_url.strip():
        return "status_url is empty"
    expanded, env_error = expand_env_refs(status_url)
    if env_error:
        return env_error
    try:
        parsed = urlsplit(expanded)
    except ValueError:
        return "status_url is not a valid URL"
    if not parsed.hostname:
        return f"status_url has no host: {status_url!r}"
    if parsed.scheme not in {"http", "https"}:
        return "status_url must use HTTP or HTTPS"
    if _RESERVED_HOST.search(expanded):
        return f"status_url is reserved for documentation and can never resolve: {expanded!r}"
    return None


# ---------------------------------------------------------------------------


def fetch_router_status(name: str, url: str) -> tuple[dict | None, bool]:
    """Ask one router for its status: (status or None, was the host there).

    TWO FACTS OUT OF ONE FETCH, and separating them is what #272 turns on. A
    failed poll used to be a single fact - "not answering" - which is the same
    thing the router parked in its own driveway with the agent correctly
    stopped produces. One of those is an outage and the other is a Tuesday, and
    an alarm that cannot tell them apart is an alarm that gets defanged.

    host_answered reads the refusal out of the exception. Nothing extra is
    probed for it: the poll that already happens carries the answer.
    """
    try:
        # Request gzip so the status payload crosses the tailnet compressed.
        req = urllib.request.Request(url, headers={"Accept-Encoding": "gzip"})  # noqa: S310
        # noqa justified, not waved through: `url` is not attacker-reachable.
        # It is `status_url` from the hub's own config file - a ConfigMap the
        # operator writes - so the scheme is fixed at deploy time and no
        # request can introduce `file:` or a custom one. Flagged now only
        # because #272 moved this call into its own function, which makes it a
        # changed line to the ratchet; the identical call has been on main
        # unflagged since the poller was written.
        with urllib.request.urlopen(req, timeout=ROUTER_POLL_TIMEOUT_S) as resp:  # noqa: S310
            encoding = (resp.headers.get("Content-Encoding") or "").strip().lower()
            body = _read_body(resp)
            status = read_json(_unpack(body) if encoding == "gzip" else body)
        if not isinstance(status, dict):
            # A JSON array, string or number is not a status document. Both
            # readers of this value call .get() on it, so storing one would
            # turn every later request into a 500 instead of the "that router
            # is not answering sensibly" it really is.
            raise ValueError(f"status was {type(status).__name__}, not an object")
        return status, True
    except (http.client.HTTPException, OSError, ValueError) as exc:
        log.debug("router %s: %s", name, exc)
        return None, host_answered(exc)


def _poll_one_router(
    reg: Registry,
    router: dict,
    error: str | None,
    health: PathHealthLog,
    lease_epoch: int | None = None,
) -> None:
    name = router["name"]
    if error is not None:
        if reg.note_router(
            name, None, reachable=False, config_error=error, lease_epoch=lease_epoch
        ):
            health.observe_router(name, None, False, config_error=True)
        return
    status, reachable = fetch_router_status(name, router["status_url"])
    # A failed fetch is recorded as unreachable rather than left at its
    # last good value. See the module docstring.
    if reg.note_router(name, status, reachable=reachable, lease_epoch=lease_epoch):
        health.observe_router(
            name, status, reachable, home_receiving=reg.home_receiving(name)
        )


def _run_poll_cycle(
    reg: Registry,
    routers: list[dict],
    config_errors: dict[str, str | None],
    health: PathHealthLog,
    pool: ThreadPoolExecutor | None,
    lease_epoch: int | None = None,
) -> None:
    def poll(*args: Any) -> None:
        # The loop is one thread for the life of the pod. If it ended here, the
        # page would show the last reading of every router for good.
        try:
            _poll_one_router(*args)
        except Exception:
            log.exception("router %s: poll failed", args[1]["name"])

    if pool is None:
        for r in routers:
            poll(reg, r, config_errors[r["name"]], health, lease_epoch)
        return
    futures = [
        pool.submit(poll, reg, r, config_errors[r["name"]], health, lease_epoch)
        for r in routers
    ]
    for fut in futures:
        fut.result()


def poll_routers(
    reg: Registry,
    routers: list[dict],
    stop: threading.Event,
    health: PathHealthLog | None = None,
) -> None:
    """Keep the Registry's copy of every router's status current, and say so.

    THIS IS THE ONLY THING THAT FETCHES /api/status. Request handling reads
    what this loop stored; it does not fetch for itself. See the /api/status
    branch in make_handler for why (#70).

    IT IS ALSO THE ONLY PLACE THE OUTSIDE OBSERVER'S READINGS COME FROM
    (#272), and they are logged on EVERY pass for EVERY router, success or
    failure. A cycle that logs nothing is a cycle indistinguishable from a
    hub that has stopped, and that indistinguishability is the entire bug.

    `health` defaults to a fresh PathHealthLog so every existing caller -
    the tests included - keeps working unchanged.

    CONFIGURATION IS CHECKED ONCE, HERE, NOT PER CYCLE (#17). `status_url`
    comes from a ConfigMap and does not change without a pod restart, so
    resolving `${VAR}` references and screening for a reserved address is done
    before the first poll rather than four times a minute for the life of the
    process. A router whose config is unusable is never dialled at all - no
    packet, no timeout to wait out - and its Registry entry and health
    line still update every cycle, so its "checked" time stays current instead of frozen
    at startup while everything else about it says broken.
    """
    health = health if health is not None else PathHealthLog()
    config_errors: dict[str, str | None] = {}
    for r in routers:
        error = router_config_error(r.get("status_url", ""))
        config_errors[r["name"]] = error
        if error is None:
            # Expanded ONCE, so the poller dials the resolved host every
            # cycle rather than re-parsing an unchanging template forever.
            r["status_url"], _ = expand_env_refs(r["status_url"])
        else:
            # LOUD, ONCE, AT STARTUP. This is the failure #17 was filed for:
            # a config that never works must say so where somebody looks
            # first, not only inside a metric nobody is paged on until #272's
            # gauges are wired into a monitor for it too.
            log.error(
                "router %s: status_url is unusable, will not be polled: %s",
                r["name"],
                error,
            )
    pool = (
        ThreadPoolExecutor(
            max_workers=min(len(routers), 8),
            thread_name_prefix="zippie-poll",
        )
        if len(routers) > 1
        else None
    )
    if reg.state_store is not None:
        reg.start_store_sync(stop)
        # Brief bounded wait for the first sync round if the share is fast,
        # without ever blocking startup if the share hangs.
        deadline = time.monotonic() + min(0.2, POLL_INTERVAL_S)
        while not stop.is_set() and time.monotonic() < deadline:
            with reg._lock:
                if reg._last_sync_ok_mono is not None:
                    break
            stop.wait(0.02)
    try:
        while not stop.is_set():
            if reg.state_store is not None:
                lease_epoch, degraded = reg.poller_lease_state()
                if not degraded and lease_epoch is None:
                    # Share is healthy and another replica holds the lease.
                    stop.wait(POLL_INTERVAL_S)
                    continue
                # Either we hold `lease_epoch`, or the share is degraded/hung
                # (lease_epoch is None) and we fall back to local polling.
            else:
                lease_epoch = None
            _run_poll_cycle(reg, routers, config_errors, health, pool, lease_epoch)
            # A client that stops reporting sends nothing for the leg log to
            # compare, so nothing in it says the client went quiet. Said here,
            # on the loop that runs whether or not anybody opens the page.
            for line in reg.stale_client_lines():
                log.info("%s", line)
            stop.wait(POLL_INTERVAL_S)
    finally:
        if pool is not None:
            pool.shutdown(wait=True)


def status_max_age_s(router_count: int) -> float:
    """How old the newest sample may be before /api/status calls it stale.

    DERIVED, NOT PICKED. One poll cycle is POLL_INTERVAL_S plus, worst case,
    ROUTER_POLL_TIMEOUT_S for each configured router - so a fleet of slow
    routers legitimately refreshes any one of them less often than a fleet of
    one, and a fixed number would report the larger fleet as stale while it was
    working correctly. STATUS_STALE_CYCLES of those, so one slow cycle cannot
    flip a healthy router.

    THIS IS NOT THE CHECK THAT CATCHES A ROUTER GOING AWAY. poll_routers
    records that as None within a cycle and it is reported unreachable
    immediately. This catches the POLLER stopping - a dead thread, a wedged
    process - which is invisible from the sample itself and would otherwise
    have the hub serving one frozen sample indefinitely.
    """
    cycle_s = POLL_INTERVAL_S + ROUTER_POLL_TIMEOUT_S * max(router_count, 1)
    return STATUS_STALE_CYCLES * cycle_s


def wants_live_read(request_path: str) -> bool:
    """True if the caller explicitly asked to bypass the poller's snapshot.

    A live read costs a round trip to a mobile router over a bonded link, so it
    is opt-in per request (`?live=1`) rather than the default for every poll
    from every phone. Anything not recognisably true is False: a typo must not
    silently put a client back on the slow path.
    """
    query = request_path.split("?", 1)[1] if "?" in request_path else ""
    return any(
        v.strip().lower() in ("1", "true", "yes")
        for v in parse_qs(query).get("live", [])
    )


def _iso(ts: float) -> str:
    """An epoch second as an unambiguous UTC timestamp.

    Named `fetched_at` rather than `fetched_at_ms`, so it is written as a
    self-describing string rather than a bare number a client has to already
    know is milliseconds. `checked_at_ms` below keeps the old numeric shape
    for whatever already reads it.
    """
    return datetime.fromtimestamp(ts, tz=timezone.utc).isoformat()


def cached_status(reg: Registry, name: str, max_age_s: float) -> tuple[int, bytes]:
    """One router's status from the poller's snapshot: (http status, body).

    Every non-200 here is the hub declining to pass off something it cannot
    stand behind as the router's current state, and each one says which case it
    is - "never asked", "the hub could not even try", "asked and it did not
    answer" and "stopped asking" are four different faults with four different
    fixes, and #17 was filed because the second and third used to be one.
    """
    status, at, reachable, config_error = reg.router_sample(name)
    if at is None:
        # NOT "not answering": nothing has been asked yet. poll_routers fetches
        # on its first pass, so this is the second or two after a restart, and
        # calling the router dead there would be a claim with no evidence.
        return 503, b'{"error":"hub has no sample yet"}'
    age_s = max(time.time() - at, 0.0)
    stale = age_s > max_age_s
    # snake_case, where /api/nodes is camelCase, because this object is merged
    # into the ROUTER's document and has to read like the keys beside it rather
    # than like the hub's own fleet view.
    meta = {
        "source": "poller",
        "age_ms": int(age_s * 1000),
        "checked_at_ms": int(at * 1000),
        "poll_interval_ms": int(POLL_INTERVAL_S * 1000),
        "max_age_ms": int(max_age_s * 1000),
        # NAMED FIELDS, NOT TWO NUMBERS A CLIENT HAS TO SUBTRACT ITSELF. Every
        # consumer of this document used to have to compare age_ms to
        # max_age_ms by hand to learn what the hub already knew - and had no
        # way at all to learn whether the router had ever actually answered,
        # since that fact was computed in fetch_router_status and thrown away
        # before it reached anything but the health log. See the module note
        # on #17.
        "reachable": bool(reachable),
        "stale": stale,
        "fetched_at": _iso(at),
    }
    if config_error:
        # THE FOURTH CASE. Distinct from "router not answering": that is the
        # network's verdict on a plausible address, and this is the hub never
        # having had one to try. 500, not 502 - the fault is the hub's own
        # configuration, not anything upstream of it.
        meta["config_error"] = config_error
        return 500, json.dumps(
            {"error": "hub is not configured to reach this router", "hub": meta}
        ).encode()
    if status is None:
        # poll_routers stores a failed fetch as None precisely so this stays
        # honest: a router that has gone away is reported unreachable, not
        # served from its last good sample until somebody notices.
        return 502, json.dumps({"error": "router not answering", "hub": meta}).encode()
    if stale:
        return 504, json.dumps(
            {"error": "router status is stale", "hub": meta}
        ).encode()
    body = dict(status)
    # Overwrites a router-side "hub" key on purpose. The freshness of the hub's
    # own answer is the one thing a client must be able to trust here, so it
    # wins over anything upstream happens to call the same thing.
    body["hub"] = meta
    return 200, json.dumps(body).encode()


def log_request(handler: BaseHTTPRequestHandler, method: str, handle) -> None:
    """Run one request and log it as one structured line.

    MODULE LEVEL, not a method on the handler, so the request-logging rule
    and the routing live in separate readable pieces. Grug Elder scored
    the make_handler closure at cyclomatic 26 against a cap of 15 with
    this inside it; the routing in _handle_get is most of that and
    predates this change, but the logging did not have to add to it.

    The line is written in a `finally`, inside its own try/except, so
    neither the response nor an exception escaping the handler depends on
    logging working. The exception is re-raised untouched:
    BaseHTTPRequestHandler's existing behaviour for a failing handler is
    preserved exactly.

    Only GET and POST come through here, which is every method the hub
    implements. Anything else is answered 501 by BaseHTTPRequestHandler
    itself, before any of our code runs, and is therefore unlogged.
    """
    # The monotonic clock for the duration, so an NTP step cannot produce
    # a negative-length request.
    t0 = time.monotonic_ns()
    handler._status = 0
    err: BaseException | None = None
    try:
        handle()
    except BaseException as exc:
        err = exc
        raise
    finally:
        try:
            log.info(
                "request method=%s route=%s path=%s status=%d duration_ms=%d error=%s",
                method,
                request_route(handler.path),
                log_value(handler.path.split("?", 1)[0]),
                handler._status,
                (time.monotonic_ns() - t0) // 1_000_000,
                type(err).__name__ if err is not None else "-",
            )
        except Exception:  # noqa: BLE001, S110 - never fail a request over its line; the logger is what failed
            pass


def check_extra_headers(extra: dict[str, str] | None) -> dict[str, str]:
    """Response headers a single response adds, minus the ones it may not.

    `extra` exists for headers only one response knows about, such as the
    Content-Encoding of a proxied body. Content-Type and Content-Length belong
    to _send and to nothing else: sending either twice is a framing bug, and a
    duplicated Content-Length is one a client resolves by desynchronising from
    the connection rather than by erroring. Refused rather than deduplicated,
    because the caller and _send disagreeing about the body is not something to
    paper over.
    """
    extra = extra or {}
    owned = [k for k in extra if k.lower() in ("content-type", "content-length")]
    if owned:
        raise ValueError(f"_send owns {sorted(owned)}; they cannot be overridden")
    return extra


def _send_upstream_response(
    handler: BaseHTTPRequestHandler, body: bytes, encoding: str
) -> None:
    """Send a proxied router body, decompressing gzip for non-gzip clients."""
    enc = encoding.strip().lower()
    wants_gzip = _accepts_gzip(handler.headers.get("Accept-Encoding"))
    if enc == "gzip":
        if wants_gzip:
            return handler._send(
                200,
                body,
                "application/json",
                {"Content-Encoding": "gzip", "Vary": "Accept-Encoding"},
            )
        try:
            plain = _unpack(body)
        except ValueError as exc:
            log.debug("proxy corrupt gzip: %s", exc)
            return handler._send(
                502, b'{"error":"router not answering"}', "application/json"
            )
        return handler._send(200, plain, "application/json")
    if enc and enc != "identity":
        return handler._send(
            200,
            body,
            "application/json",
            {"Content-Encoding": encoding.strip(), "Vary": "Accept-Encoding"},
        )
    return send_encoded(handler, 200, body, "application/json")


def proxy_to_router(handler: BaseHTTPRequestHandler, primary: dict, path: str) -> None:
    """Fetch one path from the primary router and pass it straight back.

    Used for explicit `?live=1` reads on /api/status and /api/series.

    MODULE LEVEL for the same reason traced_request is. Everything written
    inside make_handler's closure counts against make_handler's complexity, and
    Grug Elder caps that at 15 - it was already at 24 before this change, so a
    method here is a method that makes an existing problem (#58) worse. `self`
    becomes an explicit `handler` argument and nothing else moves.
    """
    status_url = primary.get("status_url", "")
    if router_config_error(status_url):
        return handler._send(
            503, b'{"error":"invalid router configuration"}', "application/json"
        )
    resolved, _ = expand_env_refs(status_url)
    target = resolved.rsplit("/api/", 1)[0] + path
    if handler.path.count("?"):
        # THE QUERY STRING RIDES ALONG, and `since` is the reason. A caller
        # holding a cursor gets a few dozen bytes back; dropping it would
        # silently turn every incremental poll into a full fetch of the hour.
        target += "?" + handler.path.split("?", 1)[1]
    # ALWAYS REQUEST GZIP UPSTREAM so router responses cross the metered
    # tailnet compressed even when the client omitted Accept-Encoding. If the
    # client does not advertise gzip, _send_upstream_response decompresses in
    # hub memory before replying.
    budget = SERIES_FETCH_TIMEOUT_S if path == "/api/series" else 10
    try:
        body, encoding = _http_get_router(target, budget)
        return _send_upstream_response(handler, body, encoding)
    except (http.client.HTTPException, OSError, ValueError) as exc:
        log.debug("proxy %s: %s", target, exc)
        return handler._send(
            502, b'{"error":"router not answering"}', "application/json"
        )


# ---------------------------------------------------------------- route bodies
#
# These are module-level functions taking the handler as their first argument,
# following `log_request` and `proxy_to_router` above rather than inventing a
# second convention.
#
# WHY OUT HERE AND NOT METHODS ON Handler (#58). The complexity Elder measures
# is over a function's WHOLE SUBTREE: `make_handler` scored cyclomatic 23 and
# cognitive 34, and almost none of that was its own - it was `_handle_get` (11)
# and `_handle_post` (11) being billed to the factory that encloses them.
# Cognitive is worse than additive, because a nested `def` raises the nesting
# depth and every control structure costs `1 + depth`: the same `if` is worth 1
# at module level and 2 inside a method inside a class inside a closure. So
# moving a body OUT is the only thing that moves the number. Shuffling code
# around inside `Handler` would have left 23 exactly where it was.
#
# It reads better for a reason unrelated to the metric, too: each of these now
# states what it needs (`reg`, `routers`) in its signature instead of reaching
# for a closure variable, so none of them can quietly grow a dependency on hub
# state that its name does not admit to.


GZIP_MIN_BYTES = 1024
_STATIC_CACHE_MAX = 64
_STATIC_CACHE_LOCK = threading.Lock()
_STATIC_CACHE: dict[str, tuple[tuple[int, int], bytes, bytes | None, str]] = {}


def _accepts_gzip(header: str | None) -> bool:
    return bool(header and "gzip" in header.lower())


def encode_body(raw: bytes, accept_encoding: str | None) -> tuple[bytes, str | None]:
    """Gzip `raw` when the client accepts it and the body is large enough."""
    if not _accepts_gzip(accept_encoding) or len(raw) < GZIP_MIN_BYTES:
        return raw, None
    return gzip.compress(raw, mtime=0), "gzip"


def _etag_matches(header: str | None, etag: str) -> bool:
    """True when an If-None-Match header matches `etag`."""
    if not header:
        return False
    target = etag.strip()
    for part in header.split(","):
        tag = part.strip()
        if tag == "*":
            return True
        if tag.startswith("W/"):
            tag = tag[2:].strip()
        if tag == target:
            return True
    return False


def _load_static(name: str) -> tuple[str, bytes, bytes | None, str] | None:
    """Resolve `name` under STATIC, then read, hash and pre-compress it.

    Returns (resolved path, raw, gzip bytes or None, etag), or None when the
    name does not resolve to a regular file inside STATIC.

    THE CONTAINMENT CHECK LIVES HERE, right before the stat and the read, and
    not in the caller. The reads are only safe on the path that was checked,
    and CodeQL (py/path-injection) only accepts a realpath followed by a
    startswith on the same value as a guard. A check in serve_static that hands
    a Path down here leaves the reads looking unguarded. The comparison is
    against root + os.sep, so "/app-evil" does not pass for "/app".

    Cached by (mtime_ns, size), so a hit costs one stat and no read.
    """
    root = os.path.realpath(STATIC)
    full = os.path.realpath(os.path.join(root, name))
    if not full.startswith(root + os.sep):
        return None
    # isfile() stats the path, and a name longer than NAME_MAX makes that
    # stat fail. isfile() swallows the OSError and answers False, so a long
    # GET gets a 404 rather than an exception out of the handler.
    if not os.path.isfile(full):
        return None
    st = os.stat(full)
    key = (st.st_mtime_ns, st.st_size)
    with _STATIC_CACHE_LOCK:
        cached = _STATIC_CACHE.get(full)
        if cached is not None and cached[0] == key:
            return full, cached[1], cached[2], cached[3]
    raw = Path(full).read_bytes()
    etag = f'"{hashlib.sha256(raw).hexdigest()[:16]}"'
    gz, enc = encode_body(raw, "gzip")
    gz_bytes = gz if enc == "gzip" else None
    with _STATIC_CACHE_LOCK:
        if len(_STATIC_CACHE) >= _STATIC_CACHE_MAX:
            _STATIC_CACHE.clear()
        _STATIC_CACHE[full] = (key, raw, gz_bytes, etag)
    return full, raw, gz_bytes, etag


def send_encoded(
    handler: BaseHTTPRequestHandler,
    code: int,
    raw: bytes,
    ctype: str,
    extra: dict[str, str] | None = None,
) -> None:
    """Send `raw`, gzipping when the client accepts it and the body is big enough."""
    body, encoding = encode_body(raw, handler.headers.get("Accept-Encoding"))
    headers = dict(extra) if extra else {}
    if encoding:
        headers["Content-Encoding"] = encoding
        headers["Vary"] = "Accept-Encoding"
    handler._send(code, body, ctype, headers or None)


def _series_response_bytes(
    snapshot: dict[str, Any],
    since_ms: int | None,
    accept_encoding: str | None,
) -> tuple[bytes, dict[str, str] | None]:
    """Build HTTP body and optional encoding headers from a cached snapshot."""
    wants_gz = _accepts_gzip(accept_encoding)
    if since_ms is None or snapshot["points"] is None:
        if wants_gz:
            return snapshot["gz"], {
                "Content-Encoding": "gzip",
                "Vary": "Accept-Encoding",
            }
        return snapshot["raw"], None
    pts = [
        p
        for p in snapshot["points"]
        if isinstance(p.get("t"), (int, float))
        and not isinstance(p.get("t"), bool)
        and p["t"] > since_ms
    ]
    raw = json.dumps(
        {
            "points": pts,
            "count": len(pts),
            "capacity": snapshot["capacity"],
            "downsampled": snapshot["downsampled"],
        }
    ).encode()
    if wants_gz:
        return gzip.compress(raw, mtime=0), {
            "Content-Encoding": "gzip",
            "Vary": "Accept-Encoding",
        }
    return raw, None


def serve_cached_series(
    handler: BaseHTTPRequestHandler, reg: Registry, primary: dict
) -> None:
    """Serve /api/series from the on-demand single-flight cache."""
    status_url = primary.get("status_url", "")
    if router_config_error(status_url):
        return handler._send(
            503, b'{"error":"invalid router configuration"}', "application/json"
        )
    resolved, _ = expand_env_refs(status_url)
    base_url = resolved.rsplit("/api/", 1)[0] + "/api/series"
    code, snapshot, err_body = reg.series_cache.get_or_fetch(primary["name"], base_url)
    if code != 200 or snapshot is None:
        return handler._send(code, err_body, "application/json")
    since_ms = _parse_since_ms(handler.path)
    body, extra = _series_response_bytes(
        snapshot, since_ms, handler.headers.get("Accept-Encoding")
    )
    return handler._send(200, body, "application/json", extra)


def serve_primary(
    handler: BaseHTTPRequestHandler, reg: Registry, routers: list[dict], path: str
) -> None:
    """/api/status, /api/series and /api/leg-after-update, for the PRIMARY router.

    COMPATIBILITY, AND IT IS NOT OPTIONAL. The iOS and Android apps fetch
    /api/status and /api/series at this name, and the name now points here
    instead of at the router. Serving only the new /api/nodes would silently
    break both apps the moment DNS moved - the phones would show "console not
    reachable" and nothing would say why.

    The primary router is the first one configured. /api/status is answered from
    what the poller last got out of it; /api/series is answered from the
    on-demand single-flight cache unless `?live=1` is requested.
    """
    # Passed in, not hung off the server object - the first version read
    # self.server.routers, which never existed, and every proxied request died
    # with an AttributeError the client saw as a hang.
    primary = next(iter(routers), None)
    if primary is None:
        return handler._send(
            503, b'{"error":"no router configured"}', "application/json"
        )
    if path == "/api/leg-after-update":
        return serve_leg_after_update(handler, reg)
    # /api/status IS ANSWERED FROM THE POLLER'S SNAPSHOT (#70). poll_routers
    # already fetches this exact document from this exact router every
    # POLL_INTERVAL_S, so re-fetching it per request bought nothing and cost a
    # round trip across the tailnet to a MOBILE router over a bonded link: 5.4 s
    # measured, against 0.03 s for the hub's own /api/nodes. The Companion app's
    # request timeout is 8 s, so the app gave up and reported "the router is not
    # answering" while the router was answering the same request in 0.87 s - the
    # component named in the error was not the component that failed.
    if path == "/api/status" and not wants_live_read(handler.path):
        code, body = cached_status(reg, primary["name"], status_max_age_s(len(routers)))
        return send_encoded(handler, code, body, "application/json")
    if path == "/api/series" and not wants_live_read(handler.path):
        return serve_cached_series(handler, reg, primary)
    # Explicit `?live=1` reads bypass caches and go live to the router behind
    # the unauthenticated LIVE_MIN_INTERVAL_S gate (#392).
    if not report_authorised(handler):
        wait = reg.live_wait_s()
        if wait > 0:
            return handler._send(
                429,
                b'{"error":"live reads are rate limited"}',
                "application/json",
                {"Retry-After": str(int(wait) + 1)},
            )
    if not reg.live_reads.acquire(blocking=False):
        return handler._send(
            503, b'{"error":"router is slow, try again"}', "application/json"
        )
    try:
        return proxy_to_router(handler, primary, path)
    finally:
        reg.live_reads.release()


def serve_static(handler: BaseHTTPRequestHandler, path: str) -> None:
    """The console's own files. Everything not claimed by an API route.

    CONFINED IN _load_static, against root + os.sep. A bare prefix comparison
    is the classic broken form of this check: "/app-evil" startswith "/app" is
    true, so a sibling directory escapes it. Flagged by review on the first
    version of this file; the separator suffix closes it.

    unquote first, or %2e%2e%2f walks straight past a check that only sees the
    encoded form. realpath() then collapses any remaining traversal and every
    symlink before the comparison, so the decision is made on the real path
    rather than on the string that was asked for.
    """
    name = "index.html" if path in ("/", "") else path.lstrip("/")
    # Block TESTKEY APKs. Decoded BEFORE the extension check, or ".ap%6b"
    # walks past a check that only sees the encoded form.
    decoded_name = unquote(name).lower()
    if decoded_name.endswith(".apk") and "testkey" in decoded_name:
        return handler._send(403, b"TESTKEY builds are not servable", "text/plain")
    try:
        loaded = _load_static(unquote(name))
    except (OSError, ValueError):
        # ValueError: an embedded NUL byte. OSError: the file vanished or
        # turned unreadable between the isfile() check and the read.
        return handler._send(404, b"not found", "text/plain")
    if loaded is None:
        return handler._send(404, b"not found", "text/plain")
    full, raw, gz_bytes, etag = loaded
    ctype = {
        "html": "text/html; charset=utf-8",
        "css": "text/css",
        "js": "text/javascript",
    }.get(os.path.splitext(full)[1].lstrip("."), "text/plain")
    req_headers = getattr(handler, "headers", None)
    if req_headers is None:
        return handler._send(200, raw, ctype)
    if _etag_matches(req_headers.get("If-None-Match"), etag):
        return handler._send(304, b"", "", {"ETag": etag, "Vary": "Accept-Encoding"})
    extra = {"ETag": etag, "Vary": "Accept-Encoding"}
    if gz_bytes is not None and _accepts_gzip(req_headers.get("Accept-Encoding")):
        extra["Content-Encoding"] = "gzip"
        return handler._send(200, gz_bytes, ctype, extra)
    return handler._send(200, raw, ctype, extra)


def report_authorised(handler: BaseHTTPRequestHandler) -> bool:
    """A GUARD, not a branch, and it answers one question only.

    A client report changes what the fleet page says. Unauthenticated, anything
    on the tailnet could invent a node or silence a real one.

    No token configured is a refusal, never a bypass: an unset ZIPPIE_HUB_TOKEN
    must not be the same thing as a matching one. compare_digest rather than ==
    so the comparison does not leak the token's prefix through its timing.
    """
    token = os.environ.get("ZIPPIE_HUB_TOKEN", "")
    offered = handler.headers.get("Authorization") or ""
    offered = offered[7:] if offered.startswith("Bearer ") else ""
    return bool(token) and secrets.compare_digest(offered, token)


def _non_negative_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def _read_json_post(handler: BaseHTTPRequestHandler) -> dict | None:
    """Read and validate a bounded JSON object POST body; sends 400 on failure."""
    try:
        length = int(handler.headers.get("Content-Length") or 0)
    except ValueError:
        handler._send(400, b'{"error":"bad length"}', "application/json")
        return None
    if length <= 0 or length > REPORT_MAX_BYTES:
        handler._send(400, b'{"error":"body 1..262144 bytes"}', "application/json")
        return None
    try:
        payload = read_json(handler.rfile.read(length))
    except TimeoutError:
        raise
    except (ValueError, OSError):
        handler._send(400, b'{"error":"body must be JSON"}', "application/json")
        return None
    if not isinstance(payload, dict):
        handler._send(
            400, b'{"error":"body must be a JSON object"}', "application/json"
        )
        return None
    return payload


def handle_home_witness(handler: BaseHTTPRequestHandler, reg: Registry) -> None:
    """POST /api/home-witness - the home end reporting packets received from a router."""
    if not report_authorised(handler):
        return handler._send(401, b'{"error":"bad token"}', "application/json")
    payload = _read_json_post(handler)
    if payload is None:
        return None
    router_name = payload.get("router")
    received = payload.get("received")
    sent = payload.get("sent", 0)
    if (
        not isinstance(router_name, str)
        or not 1 <= len(router_name) <= CLIENT_NAME_MAX
        or not _non_negative_int(received)
        or not _non_negative_int(sent)
    ):
        return handler._send(
            400,
            b'{"error":"needs router name and non-negative integer counts"}',
            "application/json",
        )
    if not reg.note_home_witness(router_name, received=received, sent=sent):
        return handler._send(400, b'{"error":"too many routers"}', "application/json")
    return handler._send(200, b'{"ok":true}', "application/json")


def handle_report(handler: BaseHTTPRequestHandler, reg: Registry) -> None:
    """POST /api/report - a client saying where it is and what it has.

    Length is checked BEFORE the read, and read() is given that exact length:
    Content-Length is attacker-controlled, and reading to EOF instead would let
    one request hold a thread for as long as it cares to keep the socket open.
    """
    if not report_authorised(handler):
        return handler._send(401, b'{"error":"bad token"}', "application/json")
    try:
        length = int(handler.headers.get("Content-Length") or 0)
    except ValueError:
        return handler._send(400, b'{"error":"bad length"}', "application/json")
    if length <= 0 or length > REPORT_MAX_BYTES:
        return handler._send(
            400, b'{"error":"body 1..262144 bytes"}', "application/json"
        )
    try:
        payload = read_json(handler.rfile.read(length))
        if not isinstance(payload, dict):
            raise ValueError("client report must be a JSON object")
        name = str(payload["name"])
    except TimeoutError:
        raise
    except (ValueError, KeyError, OSError):
        return handler._send(
            400, b'{"error":"body must be JSON with a name"}', "application/json"
        )
    if not 1 <= len(name) <= CLIENT_NAME_MAX:
        return handler._send(400, b'{"error":"bad name length"}', "application/json")
    if not reg.note_client(name, payload):
        return handler._send(400, b'{"error":"too many clients"}', "application/json")
    return handler._send(200, b'{"ok":true}', "application/json")


class _HubHTTPServer(ThreadingHTTPServer):
    """A hub HTTP listener that holds at most `max_connections` at once.

    A connection past the limit is closed as soon as it is accepted, before a
    worker thread is started for it, so stalled clients cannot exhaust threads,
    file descriptors, or pod memory.
    """

    def __init__(
        self,
        address: tuple[str, int],
        handler: type[BaseHTTPRequestHandler],
        max_connections: int | None = None,
    ) -> None:
        limit = _MAX_CONNECTIONS if max_connections is None else max_connections
        self._slots = threading.BoundedSemaphore(limit)
        self._limit = limit
        self._refused = 0
        self._refusal_logged_at: float | None = None
        super().__init__(address, handler)

    def process_request(self, request: Any, client_address: Any) -> None:
        if not self._slots.acquire(blocking=False):
            self._note_refusal(client_address)
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except BaseException:
            self._slots.release()
            raise

    def process_request_thread(self, request: Any, client_address: Any) -> None:
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._slots.release()

    def _note_refusal(self, client_address: Any) -> None:
        # At most one warning a minute, carrying the count, not one per
        # refused connection: a connection flood must not also flood pod logs.
        # Called only from the accept loop's thread.
        self._refused += 1
        now = time.monotonic()
        if self._refusal_logged_at is not None and now - self._refusal_logged_at < 60:
            return
        self._refusal_logged_at = now
        log.warning(
            "hub is holding %d connections, its limit; refused %d, the latest from %s",
            self._limit,
            self._refused,
            client_address[0],
        )
        self._refused = 0


def make_handler(reg: Registry, routers: list[dict]):

    class Handler(BaseHTTPRequestHandler):
        timeout = _REQUEST_TIMEOUT_S

        def log_message(self, fmt, *args):  # noqa: A003
            log.debug("http: " + fmt, *args)

        def _send(
            self,
            code: int,
            body: bytes,
            ctype: str,
            extra: dict[str, str] | None = None,
        ) -> None:
            # Checked BEFORE any byte of the response goes out, so a bad call
            # fails cleanly instead of half way through a response.
            extra = check_extra_headers(extra)
            # Recorded before the write, so a response the client never
            # receives still reports the status the hub chose.
            self._status = code
            self.send_response(code)
            if ctype:
                self.send_header("Content-Type", ctype)
            for key, value in extra.items():
                self.send_header(key, value)
            if code != 304:
                self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            if code != 304 and body:
                self.wfile.write(body)

        def do_GET(self):  # noqa: N802
            log_request(self, "GET", self._handle_get)

        def do_POST(self):  # noqa: N802
            log_request(self, "POST", self._handle_post)

        # THE ROUTE TABLE, and nothing else. Every body lives at module level;
        # what is left here is the one thing that genuinely has to be read as a
        # whole - which path goes where, in the order it is decided. Static
        # serving is LAST because it is the fallthrough: it claims every path no
        # API route claimed, so any route added below it would be dead.
        def _handle_get(self):
            path = self.path.split("?", 1)[0]
            if path == "/api/nodes":
                payload: dict[str, Any] = {"nodes": reg.snapshot()}
                if reg.shared_state_degraded():
                    payload["sharedStateDegraded"] = True
                body = json.dumps(payload).encode()
                return send_encoded(self, 200, body, "application/json")
            if path in _PRIMARY_ROUTES:
                return serve_primary(self, reg, routers, path)
            if path in ("/livez", "/readyz"):
                return self._send(200, b"ok", "text/plain")
            return serve_static(self, path)

        def _handle_post(self):
            path = self.path.split("?", 1)[0]
            if path == "/api/report":
                return handle_report(self, reg)
            if path == "/api/home-witness":
                return handle_home_witness(self, reg)
            return self._send(404, b"not found", "text/plain")

    return Handler


def _sync_shared_state_loop(reg: Registry, stop: threading.Event) -> None:
    """Single background thread that renews the lease and syncs shared state."""
    while not stop.is_set():
        try:
            reg.sync_store_round()
        except Exception:  # noqa: BLE001 - background sync must never die
            log.exception("shared state sync failed")
        wait_s = min(1.0, max(0.05, POLL_INTERVAL_S / 2))
        reg._sync_wakeup.wait(wait_s)
        reg._sync_wakeup.clear()


def main() -> None:
    logging.basicConfig(level=logging.INFO)
    cfg_path = os.environ.get("ZIPPIE_HUB_CONFIG", "/etc/zippie/hub.json")
    try:
        routers = json.loads(Path(cfg_path).read_text()).get("routers", [])
    except (OSError, ValueError) as exc:
        log.warning("no hub config at %s (%s); starting with no routers", cfg_path, exc)
        routers = []

    state_dir = os.environ.get("ZIPPIE_HUB_STATE_DIR", "").strip()
    state_store = (
        SharedStateStore(
            Path(state_dir),
            holder=os.environ.get("HOSTNAME") or f"pid-{os.getpid()}",
        )
        if state_dir
        else None
    )
    reg = Registry(routers, state_store=state_store)
    stop = threading.Event()
    if state_store is not None:
        reg.start_store_sync(stop)
    # Built BEFORE the poller starts, so the very first cycle is logged. The
    # first cycle after a hub restart is exactly when somebody is watching.
    health = PathHealthLog()
    threading.Thread(
        target=poll_routers, args=(reg, routers, stop, health), daemon=True
    ).start()

    port = int(os.environ.get("ZIPPIE_HUB_PORT", "8080"))
    srv = _HubHTTPServer(("", port), make_handler(reg, routers))
    log.info("zippie hub on :%d, %d router(s) configured", port, len(routers))
    try:
        srv.serve_forever()
    finally:
        stop.set()


if __name__ == "__main__":
    main()
