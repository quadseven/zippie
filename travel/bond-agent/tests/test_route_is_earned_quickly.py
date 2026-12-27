"""After a start the route waits for proof, not for a slow timer (#785).

The gate wants 8 payloads and 4096 bytes through the tunnel. One check round brings back
two payloads of 1312 bytes together (test_relay_wake.py counts them from WireGuard's
format), so the proof takes four rounds, and at one round per 5 seconds that was 15 to
20 seconds without a route over a leg that carried from the first second.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from zippie import agent as agent_module
from zippie.agent import (
    PACKET_PROVE_HURRY_ROUNDS,
    PACKET_PROVE_INTERVAL_S,
    PACKET_PROVE_MIN_BYTES,
    PACKET_PROVE_MIN_PAYLOADS,
    BondAgent,
)
from zippie.config import parse_config
from zippie.models import PathState


class _Clock:
    """Time moves only when the prover waits."""

    def __init__(self, bond, until, step=lambda: None):
        self.now, self.until, self.bond, self.step = 1000.0, 1000.0 + until, bond, step

    def wait(self, seconds):
        self.now += seconds
        self.step()
        return self.now >= self.until

    def is_set(self):
        return False


@pytest.fixture()
def bond(tmp_path, monkeypatch):
    bond = BondAgent(
        parse_config(
            {
                "agent": {"state_dir": str(tmp_path), "run_dir": str(tmp_path / "run")},
                "home": {"endpoint": "home.example", "server_public_key": "server-key"},
                "policy": {"datapath": "packet"},
                "paths": [{"name": "wan", "match": {"type": "interface", "interface": "wan0"}}],
            }
        )
    )
    stats = SimpleNamespace(delivered=0, delivered_bytes=0)
    bond._transport = SimpleNamespace(reassembler=SimpleNamespace(stats=stats))
    bond.stats, bond.pings, bond.answers = stats, [], True
    leg = bond.paths[0]
    leg.state, leg.effective_weight = PathState.UP, 100
    monkeypatch.setattr("zippie.agent.Path.exists", lambda _self: True)

    def ping(*_a, size=None, **_k):
        bond.pings.append((bond._stop.now, size))
        if bond.answers:
            stats.delivered += 1
            stats.delivered_bytes += 1216 if size else 96
        return None, 0.0

    monkeypatch.setattr(agent_module.net, "ping_rtt_ms", ping)
    monkeypatch.setattr(agent_module.time, "monotonic", lambda: bond._stop.now)
    return bond


def _run(bond, seconds):
    """The prover's own loop beside the gate; returns when the gate first opened."""
    opened = []

    def gate():
        if bond._packet_datapath_delivering():
            opened.append(bond._stop.now - 1000.0)

    bond._stop = _Clock(bond, seconds, gate)
    bond._packet_datapath_delivering()
    bond._packet_prover()
    return opened[0] if opened else None


def _rounds(bond):
    return [at for at, size in bond.pings if size]


def test_the_route_is_earned_within_three_seconds_of_a_carrying_leg(bond):
    assert _run(bond, 30) <= 3.0


def test_the_proof_itself_is_not_smaller(bond):
    _run(bond, 3)
    assert (PACKET_PROVE_MIN_PAYLOADS, PACKET_PROVE_MIN_BYTES) == (8, 4096)
    bond.stats.delivered, bond.stats.delivered_bytes = 0, 0
    bond._packet_datapath_delivering()
    bond.stats.delivered, bond.stats.delivered_bytes = 7, 9000
    assert not bond._packet_datapath_delivering()
    bond.stats.delivered, bond.stats.delivered_bytes = 9, 4095
    assert not bond._packet_datapath_delivering()


def test_once_the_route_is_earned_the_check_keeps_its_old_pace(bond):
    opened = _run(bond, 60)
    late = [at for at in _rounds(bond) if at > 1000.0 + opened]
    assert len(late) >= 5
    expected = [late[0] + n * PACKET_PROVE_INTERVAL_S for n in range(len(late))]
    assert late == expected


def test_without_a_carrying_leg_the_check_is_not_hurried(bond):
    bond.paths[0].state = PathState.DOWN
    bond.answers = False
    _run(bond, 60)
    assert len(_rounds(bond)) <= 60 / PACKET_PROVE_INTERVAL_S + 1


def test_a_tunnel_that_never_answers_is_not_hurried_for_ever(bond):
    """The rounds cross metered legs too."""
    bond.answers = False
    _run(bond, 600)
    assert len(_rounds(bond)) <= PACKET_PROVE_HURRY_ROUNDS + 600 / PACKET_PROVE_INTERVAL_S


def test_a_route_lost_and_found_again_is_hurried_again(bond):
    _run(bond, 60)
    bond._stop.now += 60  # the samples and the last delivery are now too old
    assert not bond._packet_datapath_delivering()
    lost = bond._stop.now
    bond._stop = _Clock(bond, 10)
    bond._stop.now, bond._stop.until = lost, lost + 10
    bond._stop.step = bond._packet_datapath_delivering
    bond.pings.clear()
    bond._packet_prover()
    assert sum(at <= lost + 3 for at in _rounds(bond)) >= 4


def _tunnel_starts(bond, monkeypatch):
    starts = []
    monkeypatch.setattr(agent_module.net, "write_wg_config", lambda *_a, **_k: None)
    monkeypatch.setattr(agent_module.net, "run_or_dry", lambda *_a, **_k: None)
    monkeypatch.setattr(BondAgent, "_ensure_bond_shaped", lambda _self: None)
    monkeypatch.setattr(BondAgent, "_packet_identity", lambda _self: ("key", "192.0.2.9/32"))
    monkeypatch.setattr(
        agent_module.tunnel,
        "bring_up_if_needed",
        lambda *_a, **_k: starts.append(bond._stop.now) or True,
    )
    return starts


def test_the_tunnel_starts_when_a_leg_can_send_its_first_handshake(bond, monkeypatch):
    """WireGuard sends a handshake once and tries again only after 5 seconds."""
    starts = _tunnel_starts(bond, monkeypatch)
    bond._stop = _Clock(bond, 60)
    bond._hold_tunnel_until = bond._stop.now + agent_module.PACKET_TUNNEL_HOLD_S
    bond.paths[0].state = PathState.DOWN
    bond._ensure_packet_tunnel()
    assert starts == []
    bond.paths[0].state = PathState.UP
    bond._stop.now += 1
    bond._ensure_packet_tunnel()
    assert starts == [1001.0]


def test_the_tunnel_is_not_held_back_for_ever(bond, monkeypatch):
    starts = _tunnel_starts(bond, monkeypatch)
    bond._stop = _Clock(bond, 60)
    bond._hold_tunnel_until = bond._stop.now + agent_module.PACKET_TUNNEL_HOLD_S
    bond.paths[0].state = PathState.DOWN
    bond._stop.now += agent_module.PACKET_TUNNEL_HOLD_S
    bond._ensure_packet_tunnel()
    assert len(starts) == 1
