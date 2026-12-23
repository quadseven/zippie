"""The route gate judges by the large ping's own answer (#704).

The old gate summed delivered payloads and bytes, so on 2026-08-02 the check
missed exactly the fault it was built to catch: small packets passed for
hours while every full-size one died, and 150 bytes a second of small client
traffic kept the failing tunnel's default route in place. The delivered
volume a client can fake is not evidence; the large ping's ANSWER is, because
an answer is one full-size frame round-tripped through leg, home transport
and reorder, and nothing small can produce one.

These tests drive the REAL prover loop over a scripted ping (a bounded
stand-in for the agent's stop Event runs the loop inline, one round per
script entry) and pin the three verdicts the ticket asks for: the route
waits for an answered large ping, one lost ping on a lossy link costs
nothing, and no volume of small client traffic can hide a bulk failure.
"""

from __future__ import annotations

from pathlib import Path

import zippie.net as netmod
from zippie.agent import PACKET_IFACE, BondAgent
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
    """A stand-in for the agent's stop Event that runs the prover loop for
    `rounds` rounds and then ends it, so the real loop body runs inline."""

    def __init__(self, rounds):
        self._rounds = rounds

    def wait(self, timeout):
        self._rounds -= 1
        return self._rounds < 0


def _run_prover_rounds(a, monkeypatch, ping, rounds):
    real_exists = Path.exists

    def fake_exists(self):  # type: ignore[no-untyped-def]
        if str(self) == f"/sys/class/net/{PACKET_IFACE}":
            return True
        return real_exists(self)

    monkeypatch.setattr(netmod, "ping_rtt_ms", ping)
    monkeypatch.setattr(Path, "exists", fake_exists)
    a._stop = _StopAfter(rounds)
    a._packet_prover()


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
