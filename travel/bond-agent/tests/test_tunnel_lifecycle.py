"""The tunnel lifecycle seam (#375), driven through its in-memory adapter.

test_tick_characterization.py pins the complete tick at the net boundary and
passed before the tunnel lifecycle moved. These tests run the same ticks with
MemoryTunnelHost installed and every real tunnel primitive rigged to fail, so
they prove the tick reaches the host only through the seam, and that the seam
asks for the same effects in the same order. The rest are unit tests of the
seam's parts and of the explicit TunnelPass the tick hands along.
"""

from __future__ import annotations

import logging
from pathlib import Path

import pytest
from _memory_tunnel_host import MemoryTunnelHost
from test_tick_characterization import (
    GATEWAYS,
    HOME_IP,
    MARK,
    NEW_HOME_IP,
    PACKET_IFACE,
    TABLE,
    _agent,
    _deliver,
    _legs,
    _packet_agent,
)

from zippie import net
from zippie.models import Datapath, PathConfig, PathMatch, PathRuntime, PathState
from zippie.tunnel_lifecycle import (
    NetTunnelHost,
    PacketTunnel,
    PacketTunnelSpec,
    TunnelLifecycle,
    TunnelPass,
    UplinkLoss,
)

UP, DOWN = PathState.UP, PathState.DOWN

REAL_TUNNEL_PRIMITIVES = (
    "write_wg_config",
    "wg_quick_up",
    "wg_quick_down",
    "pin_link_table",
    "ip_rule_ensure",
    "resolve_host",
    "netifd_renew",
    "netifd_bounce",
    "pin_host_route",
)


def _memory_host(monkeypatch, agent) -> MemoryTunnelHost:
    """Put the agent's whole tunnel lifecycle on a MemoryTunnelHost."""
    host = MemoryTunnelHost()
    host.now = 1000.0
    host.gateways = dict(GATEWAYS)
    host.links_with_default = set(GATEWAYS)
    agent._tunnels = TunnelLifecycle(
        agent.config, renew_cooldown_s=agent._renew_cooldown_s, host=host
    )

    def bypassed(*_args, **_kwargs):
        pytest.fail("the tunnel lifecycle reached the host without the seam")

    for name in REAL_TUNNEL_PRIMITIVES:
        monkeypatch.setattr(net, name, bypassed)
    return host


def _route_leg(i: int, *, up: bool = False) -> list[tuple]:
    out: list[tuple] = [("conf", f"pb{i}", f"{HOME_IP}:{51900 + i}", MARK + i)]
    if up:
        out.append(("up", f"pb{i}", f"198.51.100.{210 + i}/32", 1400 + i))
    gateway = GATEWAYS[f"eth{i}"]
    return out + [
        ("table", TABLE + i, f"eth{i}", gateway),
        ("rule", MARK + i, TABLE + i),
        ("resolve", HOME_IP),
    ]


def _route_pass(*, up: bool = False) -> list[tuple]:
    return _route_leg(0, up=up) + _route_leg(1, up=up)


BOTH_UP = [("leg0", "eth0", "pb0", UP, None), ("leg1", "eth1", "pb1", UP, None)]


def test_route_tick_runs_on_the_memory_host_alone(tmp_path, monkeypatch):
    agent, world = _agent(tmp_path, monkeypatch, "route")
    host = _memory_host(monkeypatch, agent)

    agent.loop_once()
    assert host.trace == _route_pass(up=True)
    assert _legs(agent) == BOTH_UP
    assert world.take("default") == [("default", (("pb0", 168), ("pb1", 168)))]

    host.trace.clear()
    world.now += 1
    agent.loop_once()
    assert host.trace == _route_pass()
    assert _legs(agent) == BOTH_UP


def test_uplink_loss_runs_on_the_memory_host_alone(tmp_path, monkeypatch):
    agent, world = _agent(tmp_path, monkeypatch, "route")
    host = _memory_host(monkeypatch, agent)
    agent.loop_once()
    host.trace.clear()

    agent._on_uplink_addr_loss("eth0")
    assert host.trace == []
    assert _legs(agent)[0] == ("leg0", None, "pb0", DOWN, "uplink eth0 lost its address")

    agent._on_uplink_route_loss("eth1")
    agent._on_uplink_route_loss("eth1")
    assert host.trace == [("renew", "eth1")]
    assert _legs(agent)[1] == ("leg1", None, "pb1", DOWN, "uplink eth1 lost its default route")

    # Rebound by the next tick, then lost again after the cooldown: renewed again.
    world.now += 1
    agent.loop_once()
    host.trace.clear()
    host.now += agent._renew_cooldown_s
    agent._on_uplink_route_loss("eth1")
    assert host.trace == [("renew", "eth1")]


def test_packet_tick_runs_on_the_memory_host_alone(tmp_path, monkeypatch):
    agent, world, transport = _packet_agent(tmp_path, monkeypatch)
    host = _memory_host(monkeypatch, agent)
    prover = ("route", ("198.51.100.200/32", "dev", PACKET_IFACE))
    pin = ("pin", HOME_IP, "eth0", GATEWAYS["eth0"])

    agent.loop_once()
    assert host.trace == [
        ("conf", PACKET_IFACE, "127.0.0.1:51830", None),
        ("up", PACKET_IFACE, "198.51.100.210/32", 1383),
        prover,
        pin,
    ]
    assert not [t for t in world.trace if t[0] == "run" and "replace" in t[1]]

    for _ in range(2):
        host.trace.clear()
        _deliver(agent, world, transport)
        agent.loop_once()
        assert host.trace == []
    assert world.take("default")[-1] == ("default", ((PACKET_IFACE, 1),))

    agent._on_uplink_addr_loss("eth1")
    assert host.trace == [pin]

    # A new home address: the old route is taken away on the same host.
    host.trace.clear()
    agent._home_ip = NEW_HOME_IP
    agent._pin_packet_endpoint(allow_resolve=False)
    assert host.trace == [("pin", NEW_HOME_IP, "eth0", GATEWAYS["eth0"]), ("unpin", HOME_IP)]


def test_loop_once_hands_one_tunnel_pass_to_each_later_step_in_order(tmp_path, monkeypatch):
    agent, _world = _agent(tmp_path, monkeypatch, "route")
    seen: list[tuple[str, object]] = []
    produced: list[TunnelPass] = []

    real_ensure = agent.ensure_tunnels

    def ensure():
        produced.append(real_ensure())
        seen.append(("ensure_tunnels", produced[-1]))
        return produced[-1]

    monkeypatch.setattr(agent, "ensure_tunnels", ensure)
    for name in ("probe_paths", "sample_counters", "apply_policy", "sync_transport"):
        real = getattr(agent, name)

        def step(tunnels, _name=name, _real=real):
            seen.append((_name, tunnels))
            return _real(tunnels)

        monkeypatch.setattr(agent, name, step)

    agent.loop_once()
    assert [name for name, _ in seen] == [
        "ensure_tunnels",
        "probe_paths",
        "sample_counters",
        "apply_policy",
        "sync_transport",
    ]
    assert all(tunnels is produced[0] for _, tunnels in seen)
    assert produced[0] == TunnelPass(datapath=Datapath.ROUTE, endpoint=HOME_IP)


def test_a_packet_pass_says_whether_the_tunnel_started(tmp_path, monkeypatch):
    agent, world, transport = _packet_agent(tmp_path, monkeypatch)
    _memory_host(monkeypatch, agent)

    first = agent.ensure_tunnels()
    assert first.datapath is Datapath.PACKET and first.endpoint is None
    assert first.packet is not None
    assert (first.packet.started, first.packet.prover_route) == (True, True)

    again = agent.ensure_tunnels()
    assert again.packet is not None
    assert (again.packet.started, again.packet.prover_route) == (False, True)


def test_steps_called_on_their_own_still_read_the_config(tmp_path, monkeypatch):
    agent, _world = _agent(tmp_path, monkeypatch, "packet")
    assert agent._pass_datapath(None) is Datapath.PACKET
    assert agent._pass_datapath(TunnelPass(datapath=Datapath.ROUTE)) is Datapath.ROUTE


# ---------------------------------------------------------------- the parts --


def _spec(tmp_path: Path, **kw) -> PacketTunnelSpec:
    fields = dict(
        conf=tmp_path / "pbz0.conf",
        iface="pbz0",
        private_key="cGtleQ==",
        address="198.51.100.210/32",
        mtu=1383,
        endpoint="127.0.0.1:51830",
        dns=["192.0.2.53"],
        peer_public_key="c2VydmVy",
        allowed_ips=["0.0.0.0/0"],
        keepalive=25,
        prover_route=("198.51.100.200/32", "dev", "pbz0"),
    )
    fields.update(kw)
    return PacketTunnelSpec(**fields)


def test_a_failed_start_forgets_the_memo_and_raises(tmp_path, caplog):
    host = MemoryTunnelHost()
    tunnel = PacketTunnel(host)
    tunnel.pinned = (HOME_IP, "eth0", None)
    host.failing_starts["pbz0"] = net.NetError("boom")
    with caplog.at_level(logging.ERROR, logger="zippie.agent"), pytest.raises(net.NetError):
        tunnel.ensure(_spec(tmp_path), on_started=lambda: pytest.fail("not started"))
    assert (tunnel.wg_params, tunnel.prover_route, tunnel.pinned) == (None, None, None)
    assert "packet-mode tunnel pbz0 failed to come up: boom" in caplog.text


def test_a_held_pass_writes_the_conf_and_starts_nothing(tmp_path):
    host = MemoryTunnelHost()
    tunnel = PacketTunnel(host)
    spec = _spec(tmp_path)
    held = tunnel.ensure(spec, on_started=lambda: pytest.fail("not started"), held=lambda: True)
    assert (held.started, held.prover_route) == (False, False)
    assert host.trace == [("conf", "pbz0", "127.0.0.1:51830", None)]

    started: list[bool] = []
    freed = tunnel.ensure(spec, on_started=lambda: started.append(True), held=lambda: False)
    assert (freed.started, freed.prover_route, started) == (True, True, [True])


def test_a_refused_prover_route_is_retried_next_pass(tmp_path):
    host = MemoryTunnelHost()
    tunnel = PacketTunnel(host)
    spec = _spec(tmp_path)
    host.refused_routes.add(spec.prover_route)
    started = []
    assert not tunnel.ensure(spec, on_started=lambda: started.append(1)).prover_route
    host.refused_routes.clear()
    host.trace.clear()
    assert tunnel.ensure(spec, on_started=lambda: started.append(1)).prover_route
    assert host.trace == [("route", spec.prover_route)]
    assert started == [1]


def test_a_changed_spec_rewrites_the_conf_once(tmp_path):
    host = MemoryTunnelHost()
    tunnel = PacketTunnel(host)
    tunnel.ensure(_spec(tmp_path), on_started=lambda: None)
    host.trace.clear()
    tunnel.ensure(_spec(tmp_path), on_started=lambda: None)
    assert host.trace == []
    tunnel.ensure(_spec(tmp_path, mtu=1300), on_started=lambda: None)
    assert host.trace == [("conf", "pbz0", "127.0.0.1:51830", None)]
    assert "cGtleQ==" not in repr(tunnel.wg_params)


def test_the_home_pin_is_asserted_once_per_target(tmp_path, caplog):
    host = MemoryTunnelHost()
    tunnel = PacketTunnel(host)
    assert tunnel.pin_host_route(HOME_IP, "eth0", "192.0.2.1")
    assert tunnel.pin_host_route(HOME_IP, "eth0", "192.0.2.1")
    assert tunnel.pin_host_route(HOME_IP, "eth1", "198.51.100.1")
    assert host.trace == [
        ("pin", HOME_IP, "eth0", "192.0.2.1"),
        ("pin", HOME_IP, "eth1", "198.51.100.1"),
    ]

    class Refusing(MemoryTunnelHost):
        def pin_host_route(self, host_ip, iface, gateway):
            return False

    refusing = PacketTunnel(Refusing())
    with caplog.at_level(logging.WARNING, logger="zippie.agent"):
        assert not refusing.pin_host_route(HOME_IP, "eth0", None)
    assert refusing.pinned is None
    assert f"could not pin {HOME_IP} via eth0" in caplog.text


def test_the_pin_is_forgotten_only_when_a_withdrawal_touched_it():
    tunnel = PacketTunnel(MemoryTunnelHost())
    tunnel.pinned = (HOME_IP, "eth0", None)
    tunnel.forget_pin_via("eth1", withdrew=False)
    assert tunnel.pinned is not None
    tunnel.forget_pin_via("eth0", withdrew=False)
    assert tunnel.pinned is None
    tunnel.pinned = (HOME_IP, "eth0", None)
    tunnel.forget_pin_via("eth1", withdrew=True)
    assert tunnel.pinned is None


def _path(name: str, iface: str, state: PathState = UP) -> PathRuntime:
    match = PathMatch(type="interface", interface=iface)
    p = PathRuntime(name=name, config=PathConfig(name=name, match=match))
    p.interface, p.state, p.wg_iface, p.effective_weight = iface, state, f"pb-{name}", 100
    return p


def test_a_route_loss_withdraws_only_live_legs_and_names_their_tunnels():
    loss = UplinkLoss(MemoryTunnelHost(), renew_cooldown_s=30.0)
    live, dead, other = _path("a", "eth0"), _path("b", "eth0", DOWN), _path("c", "eth1")
    withdrawal = loss.withdraw([live, dead, other], "eth0", "route")
    assert withdrawal.legs == ("a",)
    assert withdrawal.forget_activity == ("pb-a",)
    assert (live.interface, live.state, live.effective_weight, live.loss_pct) == (
        None,
        DOWN,
        0,
        100.0,
    )
    assert dead.interface == "eth0" and other.interface == "eth1"


def test_an_address_loss_withdraws_every_leg_on_the_link():
    loss = UplinkLoss(MemoryTunnelHost(), renew_cooldown_s=30.0)
    live, dead = _path("a", "eth0"), _path("b", "eth0", DOWN)
    withdrawal = loss.withdraw([live, dead], "eth0", "address")
    assert withdrawal.legs == ("a", "b") and withdrawal.forget_activity == ()
    assert dead.last_error == "uplink eth0 lost its address"
    assert not loss.withdraw([live, dead], "eth9", "address")


@pytest.mark.parametrize("host", [None, MemoryTunnelHost()])
def test_every_part_of_the_lifecycle_shares_one_host(host):
    tunnels = TunnelLifecycle(None, renew_cooldown_s=30.0, host=host)
    assert isinstance(tunnels.host, NetTunnelHost) if host is None else tunnels.host is host
    assert tunnels.route.host is tunnels.packet.host is tunnels.uplink.host is tunnels.host
