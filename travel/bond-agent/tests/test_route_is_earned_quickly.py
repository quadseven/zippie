"""After a start the route waits for proof, not for a slow timer (#785).

The proof is one answered large ping (#704). The prover hurries while the route
is still to be earned over a carrying leg, so the first answer lands inside a
second of a start instead of after one 5 s interval, and a lost route is
hurried again the moment it has to be re-earned.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from zippie import agent as agent_module
from zippie import tunnel as tunnel_module
from zippie.agent import (
    PACKET_PROVE_BULK_MISS_STREAK,
    PACKET_PROVE_HURRY_ROUNDS,
    PACKET_PROVE_INTERVAL_S,
    BondAgent,
)
from zippie.config import parse_config
from zippie.models import PathState


class _Clock:
    """Time moves only when the prover waits, and the control pass reads the
    gate as the walk goes. The run loop passes every
    max(0.2, probe_interval_ms / 1000) seconds - 0.5 s at the default 500 ms -
    so the wait is walked in 0.5 s gate reads, the way loop_once samples the
    gate on the live agent independently of the prover's own pace."""

    STEP = 0.5

    def __init__(self, bond, until, step=lambda: None):
        self.now, self.until, self.bond, self.step = 1000.0, 1000.0 + until, bond, step

    def wait(self, seconds):
        end = self.now + seconds
        while self.now < end:
            self.now = min(end, self.now + self.STEP)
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
    bond._transport = SimpleNamespace(reassembler=SimpleNamespace(stats=SimpleNamespace()))
    bond.pings, bond.answers = [], True
    leg = bond.paths[0]
    leg.state, leg.effective_weight = PathState.UP, 100
    monkeypatch.setattr("zippie.agent.Path.exists", lambda _self: True)

    def ping(*_a, size=None, **_k):
        bond.pings.append((bond._stop.now, size))
        # The ping's own answer is the gate's whole evidence: 12 ms when the
        # tunnel answers, no reply when it does not.
        return (12.0, 0.0) if bond.answers else (None, 100.0)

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
    bond._packet_prover(bond._stop, bond._prover_stream)
    return opened[0] if opened else None


def _rounds(bond):
    return [at for at, size in bond.pings if size]


def test_the_route_is_earned_within_three_seconds_of_a_carrying_leg(bond):
    assert _run(bond, 30) <= 3.0


def test_the_proof_is_one_answered_large_ping(bond):
    """One answered bulk round earns the route; no byte count is read.

    The first hurried wait brings the round and its answer, and the control
    pass's next 0.5 s gate read opens the route on it - one hurry step plus
    one pass, two hurry steps in all. Exactly one large ping was needed.
    """
    opened = _run(bond, 3)
    assert opened == 2 * agent_module.PACKET_PROVE_HURRY_S
    assert len([at for at, size in bond.pings if size]) == 1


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
    assert bond._packet_datapath_delivering()
    # The three misses the ladder in test_bulk_ping_answer_gates_the_route
    # pins withdraw the route; here only the pace matters, through the write
    # a real prover's missed round makes.
    for _ in range(PACKET_PROVE_BULK_MISS_STREAK):
        bond._record_bulk_ping(False, bond._prover_stream)
    assert not bond._packet_datapath_delivering()
    lost = bond._stop.now
    bond.answers = True
    bond._stop = _Clock(bond, 10)
    bond._stop.now, bond._stop.until = lost, lost + 10
    bond._stop.step = bond._packet_datapath_delivering
    bond.pings.clear()
    bond._packet_prover(bond._stop, bond._prover_stream)
    # One hurried round re-earns the route - the verdict moves the gate's
    # cached answer itself, so the very next wait falls back to the 5 s
    # interval. Only the first round is hurried; that is the hurry.
    assert bond._packet_datapath_delivering()
    rounds = _rounds(bond)
    assert rounds[0] == lost + agent_module.PACKET_PROVE_HURRY_S
    assert rounds[1] - rounds[0] == PACKET_PROVE_INTERVAL_S


def _tunnel_starts(bond, monkeypatch):
    starts = []
    monkeypatch.setattr(agent_module.net, "write_wg_config", lambda *_a, **_k: None)
    monkeypatch.setattr(agent_module.net, "run_or_dry", lambda *_a, **_k: None)
    monkeypatch.setattr(BondAgent, "_ensure_bond_shaped", lambda _self: None)
    monkeypatch.setattr(BondAgent, "_packet_identity", lambda _self: ("key", "192.0.2.9/32"))
    monkeypatch.setattr(
        tunnel_module,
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
