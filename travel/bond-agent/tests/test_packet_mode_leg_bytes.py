"""In packet mode the transport's per-link totals are the legs' byte counters (#488).

Packet mode has no per-leg WireGuard interface, so nothing wrote
`tx_bytes`/`rx_bytes` there, `free_leg_is_carrying` could never be true, and the
metered-leg damping (#258) and the metered-while-free warning (#324) were inert
on the datapath the router ships with.
"""

from zippie import policy
from zippie.models import CostClass, PathConfig, PathMatch, PathRuntime, PathState, PolicyConfig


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
    wire.rx_bytes = 7
    _agent_with(RuntimeError("no counters"), [wire]).sample_counters()
    assert wire.rx_bytes == 7


def test_a_metered_leg_is_damped_once_the_free_leg_has_received():
    """The weighting effect this turns on in packet mode."""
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
