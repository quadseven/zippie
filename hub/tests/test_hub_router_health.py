"""The hub as the OUTSIDE OBSERVER: what it sees, said in its log (#272, #406).

WHAT THESE TESTS ARE FOR. The bond went down three times in a week and nothing
alerted, because every monitor asked the router to report its own death over
the bond that was dead. The fix is that the hub - at home, on mains power,
wired, outside the failing component - states what it already knows. These
readings used to be DogStatsD gauges sent to the local Datadog agent; Datadog
is off and the agent is retired, so since #406 the hub logs them instead: one
`router_health` line per router per poll cycle. So the thing that has to be
proven is not "a function returns 0"; it is that WITH THE ROUTER MADE
UNREACHABLE, A LINE STILL ARRIVES, CARRYING THE DOWN VALUES.

A reading that merely stops arriving is the bug, not the fix: it cannot be
told from a hub that is itself down, and that ambiguity is exactly what forced
the one existing no-data monitor to be defanged.

So every load-bearing test here starts the REAL poll loop, lets it write to
the REAL hub logger, and reads the lines back off a handler attached to that
logger. Nothing on the path poll -> reading -> log line is stubbed. If any
link in poll_routers -> PathHealthLog -> log_router_health is missing, they
fail.

THE THREE ROUTER STATES ARE PRODUCED, NOT MOCKED:
  answering   a real HTTP server serving a real status document
  parked      a port nothing is listening on - the kernel refuses, instantly,
              which is the router sitting at home with the agent stopped
  gone        a socket that completes the handshake and then says nothing, so
              the poll times out with no evidence anyone was there
"""

from __future__ import annotations

import errno
import json
import logging
import socket
import threading
import time
import urllib.error
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

import hub


# A status document with four legs and only TWO of them carrying. The two that
# are not are deliberately different from each other, because "the legs are up"
# and "the bond is carrying" are different facts and this fixture has to be
# able to tell them apart:
#
#   att      no weight at all - nothing is being sent down it
#   verizon  WEIGHTED BUT WITHDRAWN FROM THE BOND, which is the exact condition
#            `zippie - legs carry a weight but NONE of them is in the bond`
#            was written for. A count that only looked at weight would report
#            three here and hide it.
ROUTER_STATUS = {
    "mode": "packet",
    "paths": [
        {
            "name": "starlink",
            "interface": "wlan0",
            "state": "up",
            "effective_weight": 10,
            "in_bond": True,
        },
        {
            "name": "tmobile",
            "interface": "wlan1",
            "state": "degraded",
            "effective_weight": 3,
            "in_bond": True,
        },
        {
            "name": "att",
            "interface": "wwan0",
            "state": "up",
            "effective_weight": 0,
            "in_bond": False,
        },
        {
            "name": "verizon",
            "interface": "wwan1",
            "state": "up",
            "effective_weight": 7,
            "in_bond": False,
        },
    ],
}
# The same router, answering perfectly well, with nothing left in the bond.
# This is a DIFFERENT fault from the router being gone, with a different fix,
# and today both read as silence.
NO_LEGS_STATUS = {
    "mode": "packet",
    "paths": [
        dict(p, effective_weight=0, in_bond=False) for p in ROUTER_STATUS["paths"]
    ],
}


# ---------------------------------------------------------------------------
# The hub's log, collected. The sink under test writes through the real
# `logging` call in hub.py; this handler only listens.
# ---------------------------------------------------------------------------


class _Collect(logging.Handler):
    def __init__(self) -> None:
        super().__init__(level=logging.INFO)
        self.lines: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.lines.append(record.getMessage())


@pytest.fixture
def log_lines():
    collector = _Collect()
    old_level = hub.log.level
    hub.log.addHandler(collector)
    hub.log.setLevel(logging.INFO)
    try:
        yield collector.lines
    finally:
        hub.log.removeHandler(collector)
        hub.log.setLevel(old_level)


def parse_health(line: str) -> dict:
    """Take one router_health line apart. Deliberately not hub's own code.

    Parsing with the emitter's own helper would make a malformed line agree
    with itself. This is the line format as a reader of the log sees it,
    written out separately so the two have to match.
    """
    head, _, rest = line.partition(" ")
    assert head == "router_health", f"not a health line: {line!r}"
    out = {}
    for part in rest.split(" "):
        key, _, value = part.partition("=")
        out[key] = value
    return out


def readings(lines: list[str], router: str | None = None) -> list[dict]:
    out = [parse_health(line) for line in lines if line.startswith("router_health ")]
    return [r for r in out if router is None or r["router"] == router]


def latest(lines: list[str], router: str) -> dict | None:
    found = readings(lines, router)
    return found[-1] if found else None


def wait_until(predicate, timeout: float = 10.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.005)
    return predicate()


# ---------------------------------------------------------------------------
# The three router states, each a real socket.
# ---------------------------------------------------------------------------


class _FakeRouterHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        pass

    def do_GET(self):  # noqa: N802
        body = json.dumps(self.server.status).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


@pytest.fixture
def answering_router():
    """A real HTTP server serving a real status document. Yields (url, srv)."""
    srv = ThreadingHTTPServer(("127.0.0.1", 0), _FakeRouterHandler)
    srv.daemon_threads = True
    srv.status = ROUTER_STATUS
    threading.Thread(
        target=srv.serve_forever,
        kwargs={"poll_interval": 0.01},
        daemon=True,
    ).start()
    try:
        yield f"http://127.0.0.1:{srv.server_address[1]}/api/status", srv
    finally:
        srv.shutdown()
        srv.server_close()


@pytest.fixture
def parked_router():
    """A port nothing listens on: the kernel refuses, and it refuses INSTANTLY.

    This is the router in its own driveway with the agent deliberately stopped,
    which is where it spends most of its life. An alarm that pages on this is
    an alarm that gets turned off.
    """
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    return f"http://127.0.0.1:{port}/api/status"


@pytest.fixture
def gone_router():
    """A socket that completes the handshake and then says nothing at all.

    THIS IS THE 598-MINUTE OUTAGE. The box was up and had no uplink, so from
    outside it was simply not there: the poll gets no evidence anybody exists
    and gives up on the clock. Produced locally rather than by dialling a
    blackhole address on the internet, so it is the same test on a laptop, on
    the runner, and on a machine with no route out at all.
    """
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    sock.listen(5)
    try:
        yield f"http://127.0.0.1:{sock.getsockname()[1]}/api/status"
    finally:
        sock.close()


@pytest.fixture
def run_poller(monkeypatch):
    """Run the REAL poll_routers until the log has seen enough, then stop.

    Not a hand-rolled call to observe_router: a test that calls the sink
    directly would pass against a poll loop that never calls it, which is this
    repository's most expensive recurring defect.
    """
    stops: list[threading.Event] = []
    threads: list[threading.Thread] = []

    def run(routers, lines, *, expect_readings, timeout=15.0, poll_timeout_s=0.1):
        # The real interval is 5 s and the real poll timeout 4 s. Both are read
        # from the module at call time, so shortening them here exercises the
        # same code on a clock a test can wait on.
        monkeypatch.setattr(hub, "POLL_INTERVAL_S", 0.01)
        monkeypatch.setattr(hub, "ROUTER_POLL_TIMEOUT_S", poll_timeout_s)
        reg = hub.Registry(routers)
        stop = threading.Event()
        stops.append(stop)
        thread = threading.Thread(
            target=hub.poll_routers, args=(reg, routers, stop), daemon=True
        )
        threads.append(thread)
        thread.start()
        wait_until(lambda: len(readings(lines)) >= expect_readings, timeout)
        return reg

    try:
        yield run
    finally:
        for stop in stops:
            stop.set()
        # JOIN, not just set: the hub logger is a channel every test in this
        # file shares, so a poller left mid-cycle by one test would log its
        # last reading into the NEXT test's collection and flip its latest.
        for thread in threads:
            thread.join(timeout=5)


def router(name, url):
    return {"name": name, "label": name, "status_url": url}


# ---------------------------------------------------------------------------
# THE ONE THAT MATTERS. Everything else here supports it.
# ---------------------------------------------------------------------------


def test_a_gone_router_reports_the_down_value_rather_than_going_absent(
    log_lines, run_poller, gone_router
):
    """THE TEST THIS ISSUE EXISTS FOR.

    With the router unreachable, readings still arrive, and they carry the
    values that mean broken. If this ever becomes "no lines were logged", the
    change has been undone: a gap in the record is what a hub restart, a
    deploy and a correctly parked router all produce, and the outage would be
    invisible again.
    """
    run_poller(
        [router("travel-router", gone_router)],
        log_lines,
        expect_readings=1,
        poll_timeout_s=0.05,
    )

    reading = latest(log_lines, "travel-router")
    assert reading is not None, "the router is gone and so is the reading"
    assert reading["reachable"] == "0"
    assert reading["answering"] == "0"
    assert reading["carrying_legs"] == "unknown"
    assert reading["config_error"] == "0"


def test_a_parked_router_is_not_a_gone_router(log_lines, run_poller, parked_router):
    """The wolf that must not be cried.

    The agent is stopped whenever the router parks on home wifi, so a failed
    poll is its NORMAL state. reachable stays 1 because the box answered - it
    refused - and that one bit is what lets a monitor page on the outage
    without paging on every correct stop.
    """
    run_poller([router("travel-router", parked_router)], log_lines, expect_readings=1)

    reading = latest(log_lines, "travel-router")
    assert reading["reachable"] == "1"
    assert reading["answering"] == "0"
    assert reading["carrying_legs"] == "unknown"


def test_answering_with_zero_legs_is_told_apart_from_not_answering(
    log_lines, run_poller, answering_router
):
    """A router serving a status document in which nothing is in the bond has
    a different cause and a different fix from a router that cannot be
    reached. Only the first is a count of zero (#707).
    """
    url, srv = answering_router
    srv.status = NO_LEGS_STATUS
    run_poller([router("travel-router", url)], log_lines, expect_readings=1)

    reading = latest(log_lines, "travel-router")
    assert reading["reachable"] == "1"
    assert reading["answering"] == "1"
    assert reading["carrying_legs"] == "0"


def test_a_carrying_router_reports_the_legs_that_are_carrying(
    log_lines, run_poller, answering_router
):
    """Two of four legs carry. One has no weight; one is weighted and OUT of
    the bond.

    Counting legs that are merely up, or merely weighted, would report three
    or four here and hide the exact failure the router-side monitors were
    written for - the hub's number has to mean what theirs means.
    """
    url, _ = answering_router
    run_poller([router("travel-router", url)], log_lines, expect_readings=1)

    reading = latest(log_lines, "travel-router")
    assert reading["reachable"] == "1"
    assert reading["answering"] == "1"
    assert reading["carrying_legs"] == "2"


def test_the_signal_recovers_and_does_not_latch(
    log_lines, run_poller, answering_router
):
    """A monitor on a signal that never returns to OK is a monitor that lies.

    The router answers, is taken away, and comes back. Every phase produces
    readings, and the last ones read healthy again - so a monitor built on
    this resolves on its own rather than sitting red until somebody clears
    it.
    """
    url, srv = answering_router
    reg = run_poller([router("travel-router", url)], log_lines, expect_readings=1)
    assert latest(log_lines, "travel-router")["carrying_legs"] == "2"

    # Take the router away for real, mid-flight, with the poller still running.
    srv.shutdown()
    srv.server_close()
    assert wait_until(
        lambda: (latest(log_lines, "travel-router") or {}).get("answering") == "0"
    )
    assert latest(log_lines, "travel-router")["carrying_legs"] == "unknown"
    sequence = readings(log_lines)
    assert sequence[-1]["answering"] == "0" and any(
        r["answering"] == "1" for r in sequence[:-1]
    ), "the down phase logged nothing at all"

    # And bring it back on the same port. Same registry, same poll loop.
    revived = ThreadingHTTPServer(
        ("127.0.0.1", int(url.rsplit(":", 1)[1].split("/")[0])), _FakeRouterHandler
    )
    revived.daemon_threads = True
    revived.status = ROUTER_STATUS
    threading.Thread(
        target=revived.serve_forever,
        kwargs={"poll_interval": 0.01},
        daemon=True,
    ).start()
    try:
        assert wait_until(
            lambda: (
                (latest(log_lines, "travel-router") or {}).get("carrying_legs") == "2"
            )
        )
        assert latest(log_lines, "travel-router")["answering"] == "1"
        assert reg.router_sample("travel-router")[0] is not None
    finally:
        revived.shutdown()
        revived.server_close()


def test_every_router_is_observed_on_every_cycle(
    log_lines, run_poller, answering_router, gone_router
):
    """One healthy router and one that is gone, both reported, every pass.

    A loop that stopped observing a router once it failed would leave the
    fleet looking smaller rather than sicker.
    """
    url, _ = answering_router
    # 2 routers x 2 full cycles.
    run_poller(
        [router("travel-router", url), router("kuro", gone_router)],
        log_lines,
        expect_readings=4,
    )

    for name in ("travel-router", "kuro"):
        assert len(readings(log_lines, name)) >= 2, f"{name} was observed once"


def test_a_config_error_router_logs_its_own_value_and_is_never_dialled(
    log_lines, run_poller
):
    """#17: the hub's own bad configuration is a fact about the hub.

    A reserved documentation address can never answer, so this router is
    never dialled at all - and its reading still arrives every cycle,
    carrying config_error=1 beside explicit values, rather than reading as
    a router that has gone away.
    """
    run_poller(
        [router("travel-router", "http://192.0.2.30:8787/api/status")],
        log_lines,
        expect_readings=1,
    )

    reading = latest(log_lines, "travel-router")
    assert reading["config_error"] == "1"
    assert reading["reachable"] == "0"
    assert reading["answering"] == "0"
    assert reading["carrying_legs"] == "unknown"


def test_the_page_and_the_log_count_the_same_legs(
    log_lines, run_poller, answering_router
):
    """/api/nodes and the health line must never disagree about `carrying`.

    They are one function now; this is what keeps them one. A hub that shows
    a human 2 while logging 3 would make the log the thing everyone believes
    and the page the thing nobody checks.
    """
    url, _ = answering_router
    reg = run_poller([router("travel-router", url)], log_lines, expect_readings=1)

    node = next(n for n in reg.snapshot() if n["name"] == "travel-router")
    assert node["carrying"] == int(latest(log_lines, "travel-router")["carrying_legs"])


# ---------------------------------------------------------------------------
# The classification that keeps the alarm quiet when it should be.
# ---------------------------------------------------------------------------


def test_a_refusal_is_evidence_the_box_is_there(parked_router):
    status, reachable = hub.fetch_router_status("travel-router", parked_router)
    assert status is None
    assert reachable is True


def test_a_timeout_is_not_evidence_of_anything(gone_router, monkeypatch):
    monkeypatch.setattr(hub, "ROUTER_POLL_TIMEOUT_S", 0.05)
    status, reachable = hub.fetch_router_status("travel-router", gone_router)
    assert status is None
    assert reachable is False


def test_the_exception_shapes_measured_from_the_live_pod_classify_correctly():
    """The three outcomes, as urllib actually produced them in the cluster.

    Measured from the running hub pod on 2026-08-22, against the real router
    over the real tailnet, rather than reasoned about from the docs:

      closed port on a live peer -> URLError(ConnectionRefusedError(111)), 0.12 s
      absent tailnet address     -> URLError(TimeoutError('timed out')), 4.00 s
      name that does not resolve -> URLError(gaierror(-2))

    Reconstructed here rather than re-dialled, so the test does not depend on
    a resolver or on anything outside this machine - a DNS service that
    answers NXDOMAIN with a landing page would otherwise turn "gone" into
    "reachable" and quietly invert the assertion.
    """
    refused = urllib.error.URLError(
        ConnectionRefusedError(errno.ECONNREFUSED, "Connection refused")
    )
    timed_out = urllib.error.URLError(TimeoutError("timed out"))
    no_name = urllib.error.URLError(socket.gaierror(-2, "Name does not resolve"))

    assert hub.host_answered(refused) is True
    assert hub.host_answered(timed_out) is False
    assert hub.host_answered(no_name) is False
    # A bare timeout, unwrapped, is the same fact.
    assert hub.host_answered(TimeoutError("timed out")) is False
    # And a host with no route to it is gone, not refusing.
    assert (
        hub.host_answered(
            urllib.error.URLError(OSError(errno.EHOSTUNREACH, "No route"))
        )
        is False
    )


def test_a_body_that_is_not_a_status_document_still_proves_the_box_is_there(
    answering_router, monkeypatch
):
    """Something served a body, so something is there - it is just not sane.

    reachable=1 answering=0 is the honest reading, and it is a different fault
    from the box being gone.
    """
    url, srv = answering_router
    srv.status = ["not", "an", "object"]
    status, reachable = hub.fetch_router_status("travel-router", url)
    assert status is None
    assert reachable is True


def test_a_malformed_paths_key_cannot_kill_the_poll_loop(
    log_lines, run_poller, answering_router
):
    """The status document arrives from a device that is, by hypothesis, sick.

    An exception on this path would take out the thread that keeps every
    router's state current, and the hub would serve a frozen snapshot with
    nothing saying why - a quieter version of the failure this change is
    about.
    """
    url, srv = answering_router
    srv.status = {"mode": "packet", "paths": "wlan0, wlan1"}
    run_poller([router("travel-router", url)], log_lines, expect_readings=2)

    reading = latest(log_lines, "travel-router")
    assert reading["answering"] == "1"
    assert reading["carrying_legs"] == "0"
    # Still going: the loop produced more than one cycle's worth.
    assert len(readings(log_lines, "travel-router")) >= 2


@pytest.mark.parametrize(
    "paths",
    [
        None,
        "wlan0",
        [None, 7, "wlan0"],
        [{"interface": "wlan0", "effective_weight": "10", "in_bond": True}],
        [{"name": "no-interface", "effective_weight": 10, "in_bond": True}],
    ],
)
def test_a_junk_status_document_counts_no_legs_and_raises_nothing(paths):
    legs = hub.bond_legs({"paths": paths})
    assert hub.carrying_legs(legs) == 0


def test_a_relay_leg_counts_even_with_no_interface():
    """A phone relaying over the tunnel has an endpoint rather than a device."""
    legs = hub.bond_legs(
        {
            "paths": [
                {
                    "name": "phone",
                    "relay_endpoint": "peer",
                    "effective_weight": 5,
                    "in_bond": True,
                }
            ]
        }
    )
    assert hub.carrying_legs(legs) == 1


# ---------------------------------------------------------------------------
# The line itself, and the ways it could silently lie.
# ---------------------------------------------------------------------------


def test_every_reading_carries_all_four_values():
    """An absent value and a zero value are not the same thing (#272, #707)."""
    reading = hub.router_health("travel-router", ROUTER_STATUS, True)
    assert set(reading) == {
        "router",
        "reachable",
        "answering",
        "carrying_legs",
        "config_error",
        "bond",
    }
    assert reading["carrying_legs"] == 2
    assert reading["bond"] == "carrying"


@pytest.mark.parametrize("reachable", [False, True], ids=["gone", "parked"])
@pytest.mark.parametrize("config_error", [False, True])
def test_an_unanswered_poll_does_not_claim_zero_carrying_legs(
    log_lines, reachable, config_error
):
    """MEASURED 2026-12-22, 13:55:36Z to 13:57:42Z: the hub lost its path to
    the router and logged carrying_legs=0 on every check, while the home end
    received about 45,000 packets a minute over the bond (#707)."""
    hub.log_router_health(hub.router_health("r", None, reachable, config_error))
    expected_bond = "parked" if reachable and not config_error else "unknown"
    assert log_lines[-1] == (
        f"router_health router=r reachable={int(reachable)} answering=0 "
        f"carrying_legs=unknown config_error={int(config_error)} bond={expected_bond}"
    )


def test_an_answered_poll_with_no_carrying_leg_says_zero(log_lines):
    """The router said so itself, so this zero is a count."""
    hub.log_router_health(hub.router_health("r", NO_LEGS_STATUS, True))
    assert log_lines[-1] == (
        "router_health router=r reachable=1 answering=1 carrying_legs=0 config_error=0 bond=down"
    )


def test_a_router_name_cannot_inject_a_second_line(log_lines):
    """The line is space-delimited and newline-terminated, so an unscrubbed
    name is an injection: the hub would report a reading nobody took."""
    hostile = "the travel router\nrouter_health router=fake reachable=1"
    hub.PathHealthLog().observe_router(hostile, None, False)

    assert len(log_lines) == 1
    line = log_lines[0]
    assert "\n" not in line
    reading = parse_health(line)
    assert reading["router"] != "fake"
    assert reading["reachable"] == "0"


def test_a_value_is_bounded():
    assert len(hub.log_value("r" * 500)) <= 100


def test_the_sink_cannot_raise_into_the_poll_loop(monkeypatch):
    """The hub's job is to keep answering. A logging failure must not stop a
    router's state being refreshed."""

    def broken(reading):
        raise OSError("no log today")

    monkeypatch.setattr(hub, "log_router_health", broken)
    # Must simply return: the poll loop calls this every cycle.
    hub.PathHealthLog().observe_router("travel-router", ROUTER_STATUS, True)
    hub.PathHealthLog().close()


def test_there_is_no_network_emitter_left_to_send_anywhere():
    """#406: the hub sends nothing. The senders this file used to drive -
    and the env builders that wired them to the retired agent - are gone,
    not merely disabled."""
    for gone in ("DogStatsDSender", "metrics_from_env", "Tracer", "tracer_from_env"):
        assert not hasattr(hub, gone), f"hub.{gone} came back"


def test_the_poller_still_works_with_no_sink_argument(
    log_lines, run_poller, answering_router
):
    """Every caller that predates this change passes three arguments."""
    url, _ = answering_router
    reg = run_poller([router("travel-router", url)], log_lines, expect_readings=1)
    assert reg.router_sample("travel-router")[0] is not None


def test_nodes_preserve_phone_observations_without_inferring_membership():
    reg = hub.Registry([router("travel-router", "http://router.invalid/api/status")])
    stats = {"listener": "ready", "from_router": 0, "refused": 0, "errors": 0}
    path = {"name": "phone", "relay_endpoint": "192.0.2.4:51999", "relay_stats": stats}
    reg.note_router("travel-router", {"paths": [path]})
    node = reg.snapshot()[0]
    assert node["legs"][0]["relay_stats"] == stats
    assert node["carrying"] == 0


def test_declared_relay_verdicts_keep_bypass_distinct_from_silence():
    status = {
        "declared_relays": ["phone-a", "phone-b", "phone-c"],
        "paths": [
            {
                "name": "phone-a",
                "interface": "br-lan",
                "rtt_ms": None,
                "in_bond": True,
                "contributing": False,
                "link_rx_bytes": 0,
                "state": "degraded",
            },
            {
                "name": "phone-b",
                "interface": "br-lan",
                "rtt_ms": 21,
                "in_bond": True,
                "contributing": True,
                "link_rx_bytes": 84,
                "state": "up",
            },
        ],
    }
    legs = {p["name"]: p for p in hub.bond_legs(status)}
    assert legs["phone-a"]["relay_state"] == "heartbeat_only"
    assert legs["phone-a"]["state"] == "down"
    assert legs["phone-b"]["relay_state"] == "carrying"
    assert legs["phone-b"]["rtt_ms"] == 21
    assert legs["phone-c"]["relay_state"] == "silent"
    assert legs["phone-c"]["state"] == "down"
    assert status["paths"][0]["state"] == "degraded"
    status["bond_standdown"] = True
    held = hub.bond_legs(status)
    assert len(held) == 3
    assert all(p["relay_state"] == "bypassed" for p in held)
    assert not any(p["contributing"] for p in held)


def _opted_out_status():
    """One carrying path, one phone off by choice, one phone gone for another reason."""
    return {
        "declared_relays": ["phone", "other"],
        "paths": [
            {
                "name": "wan",
                "interface": "eth0",
                "rtt_ms": 12,
                "in_bond": True,
                "contributing": True,
                "effective_weight": 10,
                "state": "up",
            }
        ],
        "withdrawn_legs": [
            {"name": "phone", "reason": "off_by_choice"},
            {"name": "other", "reason": "network_lost"},
            None,
            {"name": 3, "reason": "off_by_choice"},
        ],
        "idle_phones": [{"name": "phone", "age_s": 40.0}],
    }


def test_a_declared_relay_off_by_choice_is_not_a_failed_path():
    """A phone reporting off by choice is not silent and not down (#522)."""
    legs = {p["name"]: p for p in hub.bond_legs(_opted_out_status())}
    phone = legs["phone"]
    assert phone["missing"] is False
    assert phone["state"] != "down"
    assert phone["relay_state"] == "off_by_choice"
    assert phone["last_error"] == "off_by_choice"
    assert phone["in_bond"] is False
    assert phone["effective_weight"] == 0
    assert "idle_on_wifi_s" not in phone


ROAMS = {"v": 1, "state": "paused", "reason": "roaming", "age_s": 4.0}


def _roaming_status(declared):
    return {
        "declared_relays": ["phone"] if declared else [],
        "withdrawn_legs": [{"name": "phone", "leg_report": ROAMS}],
        "paths": [
            {"name": "up", "interface": "eth0", "in_bond": True, "effective_weight": 9}
        ],
    }


@pytest.mark.parametrize("declared", [True, False])
def test_a_phone_that_roams_is_not_a_failed_path(declared):
    """It holds itself back and comes home by itself: nobody has to act."""
    registry = hub.Registry([{"name": "r"}])
    here = _roaming_status(declared)
    here["withdrawn_legs"] = []
    here["paths"].append(
        {"name": "phone", "relay_endpoint": "x", "in_bond": True, "effective_weight": 9}
    )
    registry.note_router("r", here)
    registry.note_router("r", _roaming_status(declared))
    legs = {p["name"]: p for p in registry.snapshot()[0]["legs"]}
    phone = legs["phone"]
    assert phone["by_choice"] is True and phone["missing"] is False
    assert phone["state"] == "absent" and phone["relay_state"] == "roaming"
    assert phone["in_bond"] is False and phone["effective_weight"] == 0


def test_a_phone_that_roamed_and_then_went_silent_is_down_again():
    registry = hub.Registry([{"name": "r"}])
    registry.note_router("r", _roaming_status(True))
    gone = _roaming_status(True)
    gone["withdrawn_legs"] = []
    registry.note_router("r", gone)
    phone = {p["name"]: p for p in registry.snapshot()[0]["legs"]}["phone"]
    assert phone["state"] == "down" and phone["missing"] is True


def test_another_withdraw_reason_stays_a_failed_path():
    legs = {p["name"]: p for p in hub.bond_legs(_opted_out_status())}
    other = legs["other"]
    assert other["state"] == "down"
    assert other["relay_state"] == "silent"
    assert other["missing"] is True


def test_a_carrying_sibling_stays_carrying_beside_an_opted_out_phone():
    assert hub.router_health("r", _opted_out_status(), True)["bond"] == "carrying"


def test_the_page_sample_does_not_call_off_by_choice_down():
    registry = hub.Registry([{"name": "r"}])
    registry.note_router("r", _opted_out_status())
    shown = {p["name"]: p for p in registry.snapshot()[0]["legs"]}
    phone = shown["phone"]
    assert phone["missing"] is False
    assert phone["state"] != "down"
    assert phone["last_error"] == "off_by_choice"
    assert phone.get("relay_state") == "off_by_choice"
    assert "idle_on_wifi_s" not in phone
    assert shown["other"]["missing"] is True
    assert shown["other"]["state"] == "down"


def test_a_live_leg_is_not_rewritten_when_an_old_goodbye_says_off_by_choice():
    status = {
        "declared_relays": ["phone"],
        "paths": [
            {
                "name": "phone",
                "interface": "br-lan",
                "rtt_ms": 21,
                "in_bond": True,
                "contributing": True,
                "effective_weight": 10,
                "state": "up",
            }
        ],
        "withdrawn_legs": [{"name": "phone", "reason": "off_by_choice"}],
    }
    leg = hub.bond_legs(status)[0]
    assert leg["relay_state"] == "carrying"
    assert leg.get("by_choice") is not True


# ---------------------------------------------------------------------------
# Home end traffic as a second witness (#707 part 2).
# ---------------------------------------------------------------------------

# The four minute-by-minute readings recorded on 2026-12-22 around
# 13:55:36Z..13:57:42Z from #707: (packets_sent, packets_received).
_INCIDENT_2026_12_22_READINGS = (
    (2499, 4882),
    (29162, 35935),
    (27938, 45745),
    (27680, 44925),
)


def _post_witness(
    hostport: str, payload: object, bearer: str | None = "test-witness-bearer"
):
    import http.client

    headers = {"Content-Type": "application/json"}
    if bearer is not None:
        headers["Authorization"] = f"Bearer {bearer}"
    conn = http.client.HTTPConnection(hostport, timeout=10)
    try:
        conn.request(
            "POST",
            "/api/home-witness",
            body=json.dumps(payload).encode(),
            headers=headers,
        )
        resp = conn.getresponse()
        return resp.status, resp.read()
    finally:
        conn.close()


def test_home_traffic_separates_a_blind_hub_from_a_dead_bond(
    log_lines, run_poller, gone_router, monkeypatch
):
    """#707 box 3: with the router unanswered and home receiving packets from
    it (the 2026-12-22 incident readings), the hub says 'cannot see the router'
    and not that the bond is down."""
    monkeypatch.setenv("ZIPPIE_HUB_TOKEN", "test-witness-bearer")
    routers = [router("travel-router", gone_router)]
    reg = hub.Registry(routers)
    srv = ThreadingHTTPServer(("127.0.0.1", 0), hub.make_handler(reg, routers))
    srv.daemon_threads = True
    threading.Thread(
        target=srv.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True
    ).start()
    hostport = f"127.0.0.1:{srv.server_address[1]}"
    try:
        # Feed every reading from the 2026-12-22 incident over the real HTTP route.
        for sent, received in _INCIDENT_2026_12_22_READINGS:
            code, body = _post_witness(
                hostport,
                {"router": "travel-router", "sent": sent, "received": received},
            )
            assert code == 200, body

            monkeypatch.setattr(hub, "ROUTER_POLL_TIMEOUT_S", 0.05)
            log_lines.clear()
            hub._poll_one_router(reg, routers[0], None, hub.PathHealthLog())
            reading = latest(log_lines, "travel-router")
            assert reading is not None
            assert reading["reachable"] == "0"
            assert reading["answering"] == "0"
            assert reading["carrying_legs"] == "unknown"
            assert reading["config_error"] == "0"
            assert reading["bond"] == "cannot_see_router"

            node = next(n for n in reg.snapshot() if n["name"] == "travel-router")
            assert node["bond"] == "cannot_see_router"
            assert node["reason"] == "cannot see the router"
    finally:
        srv.shutdown()
        srv.server_close()


def test_the_bond_is_called_down_only_when_home_is_silent_too(
    log_lines, gone_router, monkeypatch
):
    """#707 box 4: with the router unanswered and home receiving nothing
    (even when home is still sending), the hub says the bond is down. With a
    stale or missing witness it says neither."""
    now = [1000.0]
    monkeypatch.setattr(hub.time, "time", lambda: now[0])
    monkeypatch.setattr(hub.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(hub, "ROUTER_POLL_TIMEOUT_S", 0.05)

    routers = [router("travel-router", gone_router)]
    reg = hub.Registry(routers)
    health = hub.PathHealthLog()

    # 1. Missing witness -> unknown (neither blind nor down).
    hub._poll_one_router(reg, routers[0], None, health)
    missing_reading = latest(log_lines, "travel-router")
    assert missing_reading["bond"] == "unknown"
    missing_node = next(n for n in reg.snapshot() if n["name"] == "travel-router")
    assert missing_node["bond"] == "unknown"
    assert missing_node["reason"] == "not answering"

    # 2. Fresh witness with home sending 29,162 packets and receiving 0 ->
    #    received (not sent) decides, so the bond is down.
    assert reg.note_home_witness("travel-router", received=0, sent=29162) is True
    hub._poll_one_router(reg, routers[0], None, health)
    down_reading = latest(log_lines, "travel-router")
    assert down_reading["bond"] == "down"
    down_node = next(n for n in reg.snapshot() if n["name"] == "travel-router")
    assert down_node["bond"] == "down"
    assert down_node["reason"] == "the bond is down"

    # 3. Stale silent witness -> expires back to unknown (says neither).
    now[0] += hub.HOME_WITNESS_STALE_S + 1.0
    hub._poll_one_router(reg, routers[0], None, health)
    stale_silent = latest(log_lines, "travel-router")
    assert stale_silent["bond"] == "unknown"
    stale_node = next(n for n in reg.snapshot() if n["name"] == "travel-router")
    assert stale_node["bond"] == "unknown"
    assert stale_node["reason"] == "not answering"

    # 4. Stale receiving witness -> expires back to unknown too (says neither).
    assert reg.note_home_witness("travel-router", received=35935, sent=29162) is True
    now[0] += hub.HOME_WITNESS_STALE_S + 1.0
    hub._poll_one_router(reg, routers[0], None, health)
    stale_rx = latest(log_lines, "travel-router")
    assert stale_rx["bond"] == "unknown"
    stale_rx_node = next(n for n in reg.snapshot() if n["name"] == "travel-router")
    assert stale_rx_node["bond"] == "unknown"
    assert stale_rx_node["reason"] == "not answering"


@pytest.mark.parametrize(
    "witness",
    [None, (0, 29162), (35935, 29162)],
    ids=["no-witness", "home-silent", "home-receiving"],
)
def test_a_parked_router_is_neither_blind_nor_down(log_lines, parked_router, witness):
    """#707 box 5: a router parked with its agent stopped (reachable=1,
    answering=0) stays parked/agent stopped regardless of what home reports."""
    routers = [router("travel-router", parked_router)]
    reg = hub.Registry(routers)
    if witness is not None:
        rx, tx = witness
        assert reg.note_home_witness("travel-router", received=rx, sent=tx) is True
    hub._poll_one_router(reg, routers[0], None, hub.PathHealthLog())

    reading = latest(log_lines, "travel-router")
    assert reading["reachable"] == "1"
    assert reading["answering"] == "0"
    assert reading["carrying_legs"] == "unknown"
    assert reading["config_error"] == "0"
    assert reading["bond"] == "parked"

    node = next(n for n in reg.snapshot() if n["name"] == "travel-router")
    assert node["bond"] == "parked"
    assert node["reason"] == "agent stopped"


def test_home_witness_endpoint_enforces_auth_and_rejects_bad_input(monkeypatch):
    """/api/home-witness requires the hub bearer token and validates fields."""
    monkeypatch.setenv("ZIPPIE_HUB_TOKEN", "test-witness-bearer")
    routers = [router("travel-router", "http://192.0.2.1:8787/api/status")]
    reg = hub.Registry(routers)
    srv = ThreadingHTTPServer(("127.0.0.1", 0), hub.make_handler(reg, routers))
    srv.daemon_threads = True
    threading.Thread(
        target=srv.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True
    ).start()
    hostport = f"127.0.0.1:{srv.server_address[1]}"
    try:
        # Unauthenticated / wrong bearer -> 401.
        assert (
            _post_witness(
                hostport, {"router": "travel-router", "received": 1}, bearer=None
            )[0]
            == 401
        )
        assert (
            _post_witness(
                hostport, {"router": "travel-router", "received": 1}, bearer="wrong"
            )[0]
            == 401
        )
        # Hostile or malformed payloads -> 400.
        for bad in (
            [],
            {},
            {"router": "", "received": 1},
            {"router": "x" * 65, "received": 1},
            {"router": "travel-router", "received": -1},
            {"router": "travel-router", "received": True},
            {"router": "travel-router", "received": "10"},
            {"router": "travel-router", "received": 1, "sent": -5},
            {"router": "travel-router", "received": 1, "sent": False},
        ):
            assert _post_witness(hostport, bad)[0] == 400, f"accepted {bad!r}"
        assert reg.home_receiving("travel-router") is None
    finally:
        srv.shutdown()
        srv.server_close()


def test_a_wall_clock_set_back_does_not_keep_an_old_witness_fresh(monkeypatch):
    """#707: a witness that stopped must expire even when the clock is corrected."""
    wall, mono = [1_700_003_600.0], [100.0]
    monkeypatch.setattr(hub.time, "time", lambda: wall[0])
    monkeypatch.setattr(hub.time, "monotonic", lambda: mono[0])
    reg = hub.Registry([router("travel-router", "http://192.0.2.1:8787/api/status")])
    reg.note_router("travel-router", None, reachable=False)
    assert reg.note_home_witness("travel-router", received=42) is True
    assert reg.snapshot()[0]["bond"] == "cannot_see_router"

    wall[0] -= 3600.0
    mono[0] += hub.HOME_WITNESS_STALE_S + 1.0

    assert reg.home_receiving("travel-router") is None
    assert reg.snapshot()[0]["bond"] == "unknown"


# ---------------------------------------------------------------------------
# One leg verdict, read the same way everywhere (#369).
# ---------------------------------------------------------------------------
_LEG_VERDICT_VECTORS = json.loads(
    (
        Path(__file__).resolve().parents[2]
        / "travel/bond-agent/tests/fixtures/leg_verdict_vectors.json"
    ).read_text()
)


@pytest.mark.parametrize("vector", _LEG_VERDICT_VECTORS, ids=lambda v: v["why"])
def test_the_hub_reads_a_leg_the_way_the_shared_vectors_say(vector):
    assert hub.carrying_legs([vector["leg"]]) == (1 if vector["carrying"] else 0)


def test_a_leg_whose_network_was_left_does_not_go_on_carrying():
    """The record of its last good minute still says contributing."""
    last_seen = {
        "name": "radio-5",
        "state": "up",
        "in_bond": True,
        "contributing": True,
        "effective_weight": 10,
    }
    assert hub.carrying_legs([last_seen]) == 1
    assert hub.carrying_legs([hub._left_network(last_seen)]) == 0
