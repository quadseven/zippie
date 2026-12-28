"""The route gate judges by the large ping's own answer (#704).

The old gate summed delivered payloads and bytes, so on 2026-08-02 the check
missed exactly the fault it was built to catch: small packets passed for
hours while every full-size one died, and 150 bytes a second of small client
traffic kept the failing tunnel's default route in place. The delivered
volume a client can fake is not evidence; the large ping's ANSWER is, because
an answer is one full-size frame round-tripped through leg, home transport
and reorder, and nothing small can produce one.

These tests drive the REAL prover loop over a scripted ping (a bounded
stand-in for the stop Event a prover is bound to runs the loop inline, one
round per script entry) and pin the verdicts the ticket asks for: the route
waits for an answered large ping, one lost ping on a lossy link costs
nothing, and no volume of small client traffic can hide a bulk failure. The
route is earned only by an answer, so a stream no large ping ever answered
holds no route at ANY miss streak and however much it delivers, an answered
stream holds the route through one and two misses and loses it at three, and
a stream that starts after stop_transport begins from zero and re-earns the
route only with its own first answered large ping. One prover proves one
stream: the prover of a stream that stops ends with it, so a restart leaves
ONE prover whose miss count moves once per round, and a verdict the old
stream's prover lands late - answer or miss - counts for nothing. And the
evidence is only as good as its freshness: a prover whose thread ends, or
one that hangs, records nothing more, so the gate also wants the last
answered large ping to sit inside PACKET_PROVE_ANSWER_STALE_S and closes by
itself when it does not (review of b6986ea).
"""

from __future__ import annotations

import threading
import time

from pathlib import Path

import pytest

import zippie.agent as agent_mod
import zippie.net as netmod
from zippie.agent import (
    PACKET_IFACE,
    PACKET_PROVE_ANSWER_STALE_S,
    PACKET_PROVE_BULK_PAYLOAD,
    PACKET_PROVE_HURRY_S,
    PACKET_PROVE_IDLE_S,
    PACKET_PROVE_INTERVAL_S,
    BondAgent,
)
from zippie.config import parse_config
from zippie.models import PathState


def _cfg(tmp_path: Path):
    paths = [{"name": f"leg{i}", "interface": f"eth{i}", "mtu": 1420} for i in range(2)]
    return parse_config(
        {
            "agent": {
                "private_key": "cGtleQ==",
                "state_dir": str(tmp_path / "state"),
                "run_dir": str(tmp_path / "run"),
            },
            "home": {
                "endpoint": "home.example:51900",
                "server_public_key": "c2VydmVy",
                "address_cidr": "192.0.2.10/24",
                "ports": [51900, 51901],
            },
            "policy": {"datapath": "packet", "transport_port": 51830, "mode": "aggregate"},
            "paths": paths,
        }
    )


def _agent(tmp_path):
    a = BondAgent(_cfg(tmp_path))
    a.prepare_dirs()
    for p in a.paths:
        p.interface = p.config.match.interface
        p.state = PathState.UP
        p.effective_weight = 100
    return a


class _CarryingT:
    """A transport whose reassembler hands up what the round carried.

    Ping replies and client packets both arrive as reassembler deliveries in
    the real datapath, so a test reflects them with the same helper. This is
    the surface the OLD count gate judged; the gate reads none of it now, and
    keeping it faithful is what makes a revert to volume judgment fail these
    tests at the right assertion instead of passing vacuously.
    """

    def __init__(self):
        from zippie.datapath import Reassembler

        self.reassembler = Reassembler(reorder_deadline_ms=10)

    def carry(self, payloads: int, bytes_: int) -> None:
        self.reassembler.stats.delivered += payloads
        self.reassembler.stats.delivered_bytes += bytes_

    def close(self):
        pass


class _ScriptedPing:
    """Answers the prover's two questions from a script.

    size=None is the small ping and always answers. size=PACKET_PROVE_
    BULK_PAYLOAD is the large one, answered or not per script entry:
    net.ping_rtt_ms returns (avg_rtt_ms, loss_pct), and a None rtt is the
    unanswered case the gate now judges by.
    """

    def __init__(self, bulk_answers):
        self.bulk_answers = list(bulk_answers)

    def __call__(self, host, *, interface=None, count=3, timeout_s=2, size=None):
        if size is None:
            return 40.0, 0.0
        answered = self.bulk_answers.pop(0)
        return (40.0, 0.0) if answered else (None, 100.0)


class _StopAfter:
    """A stand-in for the stop Event a prover is bound to (see
    BondAgent._new_prover_binding): wait() allows `rounds` rounds and then
    ends the loop, so the real loop body runs inline."""

    def __init__(self, rounds):
        self._rounds = rounds

    def wait(self, timeout):
        self._rounds -= 1
        return self._rounds < 0


class _RecordingStop:
    """A stop that reads the prover's own pace back as data: every interval
    the real loop hands wait() is recorded, and a fake clock moves forward by
    exactly that long, so the loop's own wait choice is what drives time.
    `rounds` works like _StopAfter's: the number of rounds allowed before the
    loop ends (0 records one wait and runs no round)."""

    def __init__(self, rounds, clock):
        self.intervals = []
        self._rounds = rounds
        self._clock = clock

    def wait(self, timeout):
        self.intervals.append(timeout)
        self._clock[0] += timeout
        self._rounds -= 1
        return self._rounds < 0


def _run_prover_rounds(a, monkeypatch, ping, rounds, stop=None, stream=None):
    """Run the real prover loop inline for `rounds` rounds.

    With no `stop` and no `stream` this drives the prover of the stream now
    live, its bounded stop and its own stream token. An explicit pair drives
    another prover's round: the OLD stream's prover after a restart, for the
    verdict a round it already had in flight lands late.
    """
    real_exists = Path.exists

    def fake_exists(self):  # type: ignore[no-untyped-def]
        if str(self) == f"/sys/class/net/{PACKET_IFACE}":
            return True
        return real_exists(self)

    monkeypatch.setattr(netmod, "ping_rtt_ms", ping)
    monkeypatch.setattr(Path, "exists", fake_exists)
    a._packet_prover(
        _StopAfter(rounds) if stop is None else stop,
        a._prover_stream if stream is None else stream,
    )


def test_the_route_waits_for_an_answered_bulk_ping(tmp_path, monkeypatch):
    """The route is earned only after a large ping was answered. Six rounds of
    small pings answering, keepalive-sized delivery piling up on the
    reassembler, the large ping never answered: presence and volume, and
    neither earns. The first answered large ping does."""
    a = _agent(tmp_path)
    t = _CarryingT()
    a._transport = t
    ping = _ScriptedPing([False] * 6)

    _run_prover_rounds(a, monkeypatch, ping, rounds=6)
    for _ in range(6):
        t.carry(2, 100)  # the round's small reply plus a keepalive, delivered
        a._packet_datapath_delivering()
    assert a._packet_datapath_delivering() is False, (
        "the route was earned without one answered large ping"
    )
    assert a._nexthops() == []

    ping.bulk_answers = [True]
    _run_prover_rounds(a, monkeypatch, ping, rounds=1)
    assert a._packet_datapath_delivering() is True
    assert a._nexthops() == [(PACKET_IFACE, 1)]


def test_small_client_traffic_does_not_hide_a_bulk_failure(tmp_path, monkeypatch):
    """The 2026-08-02 incident, run through the real gate. The route is earned
    by answered large pings; then every full-size frame dies while small
    client packets keep arriving - 150 bytes a second of them, past both of
    the old count gate's floors, which is what kept the failing route in
    place for hours. Three large pings unanswered in a row withdraw it now,
    whatever the counters say."""
    a = _agent(tmp_path)
    t = _CarryingT()
    a._transport = t

    # Earned the way a healthy tunnel earns: five rounds, every ping
    # answered, each round's two replies delivered (84 B small, 1212 B bulk -
    # the old gate's own bulk bar, met honestly).
    for _ in range(5):
        ping = _ScriptedPing([True])
        _run_prover_rounds(a, monkeypatch, ping, rounds=1)
        t.carry(2, 84 + 1212)
        a._packet_datapath_delivering()
    assert a._packet_datapath_delivering() is True

    # Bulk dies; small client traffic keeps delivering past both old floors.
    # The literal 3 is deliberate: it is the ticket's own "three in a row"
    # (PACKET_PROVE_BULK_MISS_STREAK), pinned here rather than imported so
    # this file runs on the old gate too and fails at the assertion below
    # instead of at collection.
    for _ in range(3):
        t.carry(15, 750)  # one 5 s round of 150 B/s small client packets
        ping = _ScriptedPing([False])
        _run_prover_rounds(a, monkeypatch, ping, rounds=1)
        a._packet_datapath_delivering()

    assert a._packet_datapath_delivering() is False, (
        "small client traffic kept a bulk failure hidden"
    )
    assert a._nexthops() == [], "the route survived the death of every full-size frame"


def test_one_lost_bulk_ping_does_not_withdraw_the_route(tmp_path, monkeypatch):
    """One lost large ping on a lossy link is evidence of loss, not of a bulk
    path that died: the withdraw needs three in a row, so the route stays put
    through the miss and the answer that follows it."""
    a = _agent(tmp_path)
    t = _CarryingT()
    a._transport = t

    ping = _ScriptedPing([True])
    _run_prover_rounds(a, monkeypatch, ping, rounds=1)
    assert a._packet_datapath_delivering() is True

    ping = _ScriptedPing([False, True])
    _run_prover_rounds(a, monkeypatch, ping, rounds=2)
    assert a._packet_datapath_delivering() is True
    assert a._nexthops() == [(PACKET_IFACE, 1)]


def test_a_stream_that_was_never_answered_never_earns_the_route(tmp_path, monkeypatch):
    """No answer, no route - at ANY miss streak, and whatever the small
    client traffic piles up. A miss streak is not proof: it records that
    the large ping asked and nobody answered, which is the opposite, and
    delivered volume was never proof either. So a stream no large ping has
    been answered on holds no route before the first verdict, after one
    miss and after two, however much small traffic delivers in between."""
    a = _agent(tmp_path)
    t = _CarryingT()
    a._transport = t

    # Streak 0: no verdict on the stream at all, while 150 bytes a second
    # of small client traffic delivers past both floors the old count gate
    # read - 30 payloads and 4500 bytes inside its own 30 s window.
    t.carry(15, 2_250)  # 15 s at the incident's 150 B/s
    a._packet_datapath_delivering()  # the old count gate's baseline read
    t.carry(15, 2_250)
    t.carry(15, 2_250)
    assert a._packet_datapath_delivering() is False, (
        "delivered volume alone earned the route with no large ping answered"
    )
    assert a._nexthops() == []

    # The large ping asks and nobody answers, the small client traffic
    # still arriving at the incident's 150 B/s: one miss, then a second.
    for _ in range(2):
        _run_prover_rounds(a, monkeypatch, _ScriptedPing([False]), rounds=1)
        t.carry(15, 2_250)
        assert a._packet_datapath_delivering() is False, (
            "a stream no large ping was ever answered on kept the route on its miss streak"
        )
    assert a._nexthops() == []


def test_misses_one_and_two_after_an_answer_keep_the_route(tmp_path, monkeypatch):
    """An answered large ping is the stream's proof of bulk, and one lost
    ping does not spend it (the ticket's lossy-link box): the withdraw
    needs three in a row, so a first miss and then a second leave the
    route in place."""
    a = _agent(tmp_path)
    t = _CarryingT()
    a._transport = t

    _run_prover_rounds(a, monkeypatch, _ScriptedPing([True]), rounds=1)
    assert a._packet_datapath_delivering() is True

    _run_prover_rounds(a, monkeypatch, _ScriptedPing([False]), rounds=1)
    assert a._packet_datapath_delivering() is True, "one unanswered large ping withdrew the route"
    _run_prover_rounds(a, monkeypatch, _ScriptedPing([False]), rounds=1)
    assert a._packet_datapath_delivering() is True, "two unanswered large pings withdrew the route"
    assert a._nexthops() == [(PACKET_IFACE, 1)]


def test_three_misses_after_an_answer_withdraw_the_route(tmp_path, monkeypatch):
    """Three unanswered large pings in a row spend the proof and the route
    goes with it - the same 15 s a failing tunnel took to lose the route
    under the old count gate. With small client traffic still arriving
    across the three misses, that withdrawal is the 2026-08-02 box above
    (test_small_client_traffic_does_not_hide_a_bulk_failure)."""
    a = _agent(tmp_path)
    t = _CarryingT()
    a._transport = t

    _run_prover_rounds(a, monkeypatch, _ScriptedPing([True]), rounds=1)
    assert a._packet_datapath_delivering() is True

    for _ in range(3):
        _run_prover_rounds(a, monkeypatch, _ScriptedPing([False]), rounds=1)
    assert a._packet_datapath_delivering() is False, (
        "three unanswered large pings in a row kept the route"
    )
    assert a._nexthops() == []


def test_a_new_stream_starts_from_zero(tmp_path, monkeypatch):
    """stop_transport ends a stream and its proof ends with it: the next
    stream earns nothing from the last one's answered large ping, however
    much small traffic it delivers, until one of its own large pings is
    answered."""
    a = _agent(tmp_path)
    t = _CarryingT()
    a._transport = t

    _run_prover_rounds(a, monkeypatch, _ScriptedPing([True]), rounds=1)
    assert a._packet_datapath_delivering() is True

    a.stop_transport()
    t2 = _CarryingT()
    a._transport = t2
    t2.carry(15, 2_250)
    a._packet_datapath_delivering()  # the old count gate's baseline read
    t2.carry(15, 2_250)
    t2.carry(15, 2_250)
    assert a._packet_datapath_delivering() is False, (
        "the old stream's answered ping vouched for a new one"
    )
    assert a._nexthops() == []

    _run_prover_rounds(a, monkeypatch, _ScriptedPing([True]), rounds=1)
    assert a._packet_datapath_delivering() is True
    assert a._nexthops() == [(PACKET_IFACE, 1)]


def _bind_and_earn(a, monkeypatch):
    """Bind a stream the way start_transport does - its own stop Event and
    its own stream token - and earn it the route with one answered large
    ping. Returns the (stop, stream) pair."""
    stop, stream = a._new_prover_binding()
    _run_prover_rounds(a, monkeypatch, _ScriptedPing([True]), rounds=1, stream=stream)
    return stop, stream


def test_stop_transport_ends_the_old_streams_prover(tmp_path, monkeypatch):
    """The prover thread used to end only at agent shutdown, and
    start_transport started another, so one restart left TWO provers writing
    the same miss count. One prover proves one stream now: stop_transport
    sets the old prover's stop, the new stream's prover starts unended, and
    driven again with the Event stop_transport set, the old prover asks
    nothing at all."""
    a = _agent(tmp_path)
    a._transport = _CarryingT()
    stop1, stream1 = _bind_and_earn(a, monkeypatch)
    assert a._packet_datapath_delivering() is True
    assert a._nexthops() == [(PACKET_IFACE, 1)]

    # The restart: stop_transport ends the stream, the next one begins, and
    # start_transport binds its prover to a fresh pair.
    a.stop_transport()
    stop2, stream2 = a._new_prover_binding()
    assert stream2 != stream1
    assert stop1.is_set(), "stop_transport did not end the old prover"
    assert not stop2.is_set(), "the new stream's prover was ended at birth"

    asked = []

    def counting_ping(host, *, interface=None, count=3, timeout_s=2, size=None):
        asked.append(size)
        return 40.0, 0.0

    monkeypatch.setattr(netmod, "ping_rtt_ms", counting_ping)
    a._packet_prover(stop1, stream1)
    assert asked == [], "the ended prover asked again after its stream stopped"


def test_a_late_verdict_for_the_ended_stream_counts_for_nothing(tmp_path, monkeypatch):
    """The round the old prover had in flight when its stream ended - its
    large ping already out - lands its verdict after the new stream began.
    On the head before this fix that late answer marked the NEW stream and
    handed it the route without one answered large ping of its own; now a
    verdict for an ended stream's token counts for nothing, and the new
    stream earns its route only with its own answered large ping."""
    a = _agent(tmp_path)
    a._transport = _CarryingT()
    _stop1, stream1 = _bind_and_earn(a, monkeypatch)
    a.stop_transport()
    a._transport = _CarryingT()
    _stop2, stream2 = a._new_prover_binding()

    _run_prover_rounds(a, monkeypatch, _ScriptedPing([True]), rounds=1, stream=stream1)
    assert a._bulk_ping_answered is False, "a late answer for the old stream marked the new one"
    assert a._packet_datapath_delivering() is False, (
        "a late answer for the old stream earned the new one the route"
    )
    assert a._nexthops() == []

    _run_prover_rounds(a, monkeypatch, _ScriptedPing([True]), rounds=1, stream=stream2)
    assert a._packet_datapath_delivering() is True
    assert a._nexthops() == [(PACKET_IFACE, 1)]


def test_the_miss_count_belongs_to_one_prover(tmp_path, monkeypatch):
    """Each round of the new stream's prover moves the miss count by exactly
    one, and the old stream's late verdicts, answer or miss, move it not at
    all: two provers used to write the count together, so three misses were
    reached in half the time."""
    a = _agent(tmp_path)
    a._transport = _CarryingT()
    _stop1, stream1 = _bind_and_earn(a, monkeypatch)
    a.stop_transport()
    a._transport = _CarryingT()
    _stop2, stream2 = a._new_prover_binding()
    # The new stream earns the route its own way first - the miss count is
    # being spent against a route that exists.
    _run_prover_rounds(a, monkeypatch, _ScriptedPing([True]), rounds=1, stream=stream2)
    assert a._packet_datapath_delivering() is True

    for i in (1, 2):
        _run_prover_rounds(a, monkeypatch, _ScriptedPing([False]), rounds=1, stream=stream2)
        assert a._bulk_ping_miss_streak == i
        _run_prover_rounds(a, monkeypatch, _ScriptedPing([True]), rounds=1, stream=stream1)
        assert a._bulk_ping_miss_streak == i, "a late old answer reset the new stream's miss count"
        _run_prover_rounds(a, monkeypatch, _ScriptedPing([False]), rounds=1, stream=stream1)
        assert a._bulk_ping_miss_streak == i, "a late old miss moved the new stream's count"
        assert a._packet_datapath_delivering() is True
    _run_prover_rounds(a, monkeypatch, _ScriptedPing([False]), rounds=1, stream=stream2)
    assert a._bulk_ping_miss_streak == 3
    assert a._packet_datapath_delivering() is False, (
        "three misses of one prover did not withdraw the route"
    )
    assert a._nexthops() == []


def test_a_prover_thread_that_ends_loses_the_route_when_the_answer_goes_stale(
    tmp_path, monkeypatch
):
    """Review of b6986ea, row 1. A ping that raises something outside the
    ping's own faults - a changed return shape - fails loud now, and the real
    prover's thread ends there. Nothing records a miss after that, so the
    miss ladder cannot close the gate; recency does, and the gate reads its
    age off time.monotonic(), so the test moves that clock. The route holds
    while the last answered large ping is inside PACKET_PROVE_ANSWER_STALE_S
    and is gone once it is not, instead of the last answer counting for
    ever."""
    a = _agent(tmp_path)
    a._transport = _CarryingT()
    _bind_and_earn(a, monkeypatch)
    assert a._packet_datapath_delivering() is True
    base = a._bulk_ping_answered_monotonic
    assert base is not None

    def changed_return_shape(host, *, interface=None, count=3, timeout_s=2, size=None):
        if size == PACKET_PROVE_BULK_PAYLOAD:
            raise RuntimeError("the unpack of a changed return shape fails here")
        return 40.0, 0.0

    with pytest.raises(RuntimeError):
        _run_prover_rounds(a, monkeypatch, changed_return_shape, rounds=1)

    monkeypatch.setattr(time, "monotonic", lambda: base + PACKET_PROVE_ANSWER_STALE_S + 1.0)
    assert a._packet_datapath_delivering() is False, (
        "a prover thread that ended left the last answer counting for ever"
    )
    assert a._nexthops() == []


def test_a_hung_prover_loses_the_route_when_the_answer_goes_stale(tmp_path, monkeypatch):
    """Review of b6986ea, row 2. A prover that hangs records nothing, so the
    miss ladder cannot move and only recency closes the gate. The route holds
    while the last answer is recent, with the prover genuinely blocked the
    whole time, and closes by itself once the window has passed."""
    a = _agent(tmp_path)
    a._transport = _CarryingT()
    _bind_and_earn(a, monkeypatch)
    base = a._bulk_ping_answered_monotonic
    assert base is not None

    hang = threading.Event()

    def hung(host, *, interface=None, count=3, timeout_s=2, size=None):
        hang.wait(30)
        return 40.0, 0.0

    monkeypatch.setattr(netmod, "ping_rtt_ms", hung)
    stop = threading.Event()
    prover = threading.Thread(target=a._packet_prover, args=(stop, a._prover_stream), daemon=True)
    prover.start()
    try:
        # No verdict can land while the prover hangs. The route survives on
        # the freshness of the answer the stream earned...
        assert a._packet_datapath_delivering() is True
        monkeypatch.setattr(time, "monotonic", lambda: base + PACKET_PROVE_ANSWER_STALE_S + 1.0)
        # ...and closes on its own once that window has passed.
        assert a._packet_datapath_delivering() is False
    finally:
        stop.set()
        hang.set()
        prover.join(timeout=10)
    assert not prover.is_alive()


def test_a_wall_clock_jump_does_not_end_the_route(tmp_path, monkeypatch):
    """Review of fd51025. The router has no battery clock, so the time it
    gets from the network can jump when it first arrives after a cold boot.
    The gate reads its age off time.monotonic(), which never jumps, so a
    wall-clock jump of an hour right after an answered ping must leave the
    route standing, nexthops and all."""
    a = _agent(tmp_path)
    a._transport = _CarryingT()
    _bind_and_earn(a, monkeypatch)
    assert a._bulk_ping_answered_monotonic is not None

    real_now = agent_mod._now_ms
    monkeypatch.setattr(agent_mod, "_now_ms", lambda: real_now() + 3_600_000)
    assert a._packet_datapath_delivering() is True, (
        "a wall-clock jump after a cold boot cut the route"
    )
    assert a._nexthops() != []


def test_the_bulk_ping_slows_only_while_idle_and_answered(tmp_path, monkeypatch):
    """The check's idle pace (#704): an idle bond asks the large question
    every PACKET_PROVE_IDLE_S instead of every PACKET_PROVE_INTERVAL_S, and
    the very next wait is back at the working interval from the first missed
    large ping or the first client byte. The idle pace wants two things at
    once - the bond reading idle AND every large ping so far answered - so a
    sick tunnel never enjoys the quiet: one miss in the streak, and the
    working pace returns. The hurry ladder (route still to be earned) keeps
    its own pace and is not part of this box; the idle predicate itself is
    #701's tested machinery and stands in here as a flag, because this box
    is about what the prover does with the verdict, not how the verdict is
    reached."""

    a = _agent(tmp_path)
    a._transport = _CarryingT()

    clock = [1000.0]
    monkeypatch.setattr(agent_mod.time, "monotonic", lambda: clock[0])
    idle = [False]
    monkeypatch.setattr(a, "_packet_is_idle", lambda: idle[0])

    # Six rounds on one script: two at the working pace, two idle, one that
    # loses the large ping, one that answers again. The idle flag moves
    # between rounds the way client traffic arrives and leaves. A round call
    # records the wait chosen BEFORE the round and the one chosen after it,
    # which is exactly the pace the loop will live at next.
    ping = _ScriptedPing([True, True, True, True, False, True])
    paced = []

    def one_round():
        stop = _RecordingStop(1, clock)
        _run_prover_rounds(a, monkeypatch, ping, rounds=1, stop=stop)
        paced.extend(stop.intervals)

    one_round()
    assert a._route_earned is True, "the first answered bulk ping earns the route"
    one_round()
    idle[0] = True
    one_round()
    one_round()
    idle[0] = False
    one_round()
    assert a._bulk_ping_miss_streak == 1
    assert a._route_earned is True, "one lost ping must not withdraw the route"
    one_round()
    idle[0] = True

    # One more wait, no round: the pace the loop would live at now, with the
    # large ping answered again and the bond idle.
    quiet = _RecordingStop(0, clock)
    _run_prover_rounds(a, monkeypatch, ping, rounds=1, stop=quiet)
    paced.extend(quiet.intervals)

    assert paced == [
        PACKET_PROVE_HURRY_S,  # pre: still to be earned - the hurry ladder, untouched
        PACKET_PROVE_INTERVAL_S,  # post: earned, client traffic moving
        PACKET_PROVE_INTERVAL_S,  # pre: the idle flag has not moved yet
        PACKET_PROVE_INTERVAL_S,  # post
        PACKET_PROVE_IDLE_S,  # pre: idle and every large ping answered
        PACKET_PROVE_IDLE_S,  # post
        PACKET_PROVE_IDLE_S,  # pre
        PACKET_PROVE_IDLE_S,  # post
        PACKET_PROVE_INTERVAL_S,  # pre: the client byte is back - working pace at once
        PACKET_PROVE_INTERVAL_S,  # post: this round lost the large ping
        PACKET_PROVE_INTERVAL_S,  # pre: one miss in the streak - no idle quiet for a sick tunnel
        PACKET_PROVE_INTERVAL_S,  # post: answered again, idle flag not yet moved
        PACKET_PROVE_IDLE_S,  # pre: answered and idle again - the quiet returns
    ]
    assert paced[0] == 0.5 and paced[4] == 15.0 and paced[-1] == 15.0, (
        "the hurry ladder keeps 0.5 s and the idle pace is 15 s, as the ticket asks"
    )
