"""Packet-mode counter regression cases, including unreadable transport totals."""

from types import SimpleNamespace

from zippie import policy

from zippie.models import (
    CostClass,
    Datapath,
    PathConfig,
    PathMatch,
    PathRuntime,
    PathState,
    PolicyConfig,
)


class _Transport:
    def __init__(self, counts):
        self._counts = counts

    def link_bytes(self):
        if isinstance(self._counts, Exception):
            raise self._counts
        return self._counts


class _Series:
    def append(self, paths):
        pass


def _agent_with(counts, paths):
    from zippie import agent as agent_mod

    a = object.__new__(agent_mod.BondAgent)
    a.config = SimpleNamespace(policy=PolicyConfig(datapath=Datapath.PACKET))
    a.paths = paths
    a._transport = _Transport(counts)
    a._transport_ids = {p.name: i for i, p in enumerate(paths)}
    a._series = _Series()
    return a


def _path(name, cost):
    cfg = PathConfig(
        name=name, match=PathMatch(type="interface", interface="eth0"), cost_class=cost
    )
    p = PathRuntime(name=name, config=cfg)
    p.state = PathState.UP
    p.has_ever_answered = True
    return p


def test_a_free_leg_that_receives_is_judged_carrying():
    wire = _path("wire", CostClass.FREE)
    _agent_with({0: (5000, 4000)}, [wire]).sample_counters()
    assert (wire.tx_bytes, wire.rx_bytes) == (5000, 4000)
    assert policy.free_leg_is_carrying([wire])


def test_a_free_leg_that_only_sends_is_not():
    wire = _path("wire", CostClass.FREE)
    _agent_with({0: (5000, 0)}, [wire]).sample_counters()
    assert not policy.free_leg_is_carrying([wire])


def test_unreadable_totals_leave_the_leg_as_it_was():
    wire = _path("wire", CostClass.FREE)
    wire.tx_bytes, wire.rx_bytes = 11, 7
    _agent_with(RuntimeError("no counters"), [wire]).sample_counters()
    assert (wire.tx_bytes, wire.rx_bytes) == (11, 7)


def test_a_metered_leg_is_damped_once_the_free_leg_has_received():
    """The weighting effect supplied by the base-branch routing fix."""
    wire = _path("wire", CostClass.FREE)
    phone = _path("phone", CostClass.METERED)
    cfg = PolicyConfig()
    before = policy.effective_weight(
        phone, cfg, free_leg_carrying=policy.free_leg_is_carrying([wire, phone])
    )
    _agent_with({0: (5000, 4000), 1: (100, 100)}, [wire, phone]).sample_counters()
    carrying = policy.free_leg_is_carrying([wire, phone])
    after = policy.effective_weight(phone, cfg, free_leg_carrying=carrying)
    assert carrying
    assert after < before


def test_removed_link_loses_stale_receive_proof():
    wire = _path("wire", CostClass.FREE)
    wire.tx_bytes, wire.rx_bytes = 11, 7
    _agent_with({}, [wire]).sample_counters()
    assert (wire.tx_bytes, wire.rx_bytes) == (0, 0)
    assert not policy.free_leg_is_carrying([wire])
