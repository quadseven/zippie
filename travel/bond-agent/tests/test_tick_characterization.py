"""Characterization of the complete bond control tick at the host boundary (#375).

Each test runs BondAgent.loop_once end to end, in route mode and in packet
mode, plus the kernel monitor's two uplink-loss handlers, against a recording
fake of every host primitive the tick reaches. The assertions pin what the
tick asks the host to do, in order, and the leg, route and transport state it
leaves behind.

The file passes unchanged on the tick from before its tunnel lifecycle moved
behind a host seam. If one of these starts
failing, a refactor changed real behaviour, not just its shape.
"""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any


from zippie import agent as agent_mod
from zippie import isp, net, wifi
from zippie.agent import PACKET_IFACE, BondAgent
from zippie.config import parse_config
from zippie.leg_roster import MemoryRosterHost
from zippie.models import Datapath, PathState

HOME_IP = "203.0.113.10"
NEW_HOME_IP = "203.0.113.20"
GATEWAYS = {"eth0": "192.0.2.1", "eth1": "198.51.100.1"}


def _cfg(tmp_path: Path, datapath: str):
    return parse_config(
        {
            "agent": {
                "state_dir": str(tmp_path / "state"),
                "run_dir": str(tmp_path / "run"),
            },
            "home": {
                "endpoint": f"{HOME_IP}:51900",
                "server_public_key": "c2VydmVy",
                "address_cidr": "198.51.100.99/24",
                "tunnel_ip": "198.51.100.200",
                "ports": [51900, 51901],
                "dns": ["192.0.2.53"],
            },
            "policy": {"datapath": datapath, "mode": "aggregate", "transport_port": 51830},
            "paths": [
                {
                    "name": f"leg{i}",
                    "interface": f"eth{i}",
                    "mtu": 1400 + i,
                    "private_key": f"bGVne2l9{i}",
                    "address_cidr": f"198.51.100.{210 + i}/32",
                }
                for i in range(2)
            ],
        }
    )


class HostWorld:
    """Every host primitive the tick reaches, faked, with an ordered effect trace."""

    def __init__(self) -> None:
        self.trace: list[tuple] = []
        self.gateways = dict(GATEWAYS)
        self.up: set[str] = set()
        self.now = 1000.0

    # -- effects: recorded in order -------------------------------------
    def write_wg_config(self, path, **kw):
        self.trace.append(("conf", Path(path).stem, kw.get("endpoint"), kw.get("fwmark")))
        Path(path).write_text("[Interface]\n")

    def wg_quick_up(self, conf, iface, *, address=None, mtu=1420):
        self.trace.append(("up", iface, address, mtu))
        self.up.add(iface)

    def wg_quick_down(self, conf, iface=None):
        self.trace.append(("down", iface))
        self.up.discard(iface)

    def pin_link_table(self, table, iface, gateway):
        self.trace.append(("table", table, iface, gateway))
        return gateway is not None

    def ip_rule_ensure(self, mark, table):
        self.trace.append(("rule", mark, table))

    def resolve_host(self, host, **_kw):
        self.trace.append(("resolve", host))
        return HOME_IP

    def netifd_renew(self, iface):
        self.trace.append(("renew", iface))

    def netifd_bounce(self, iface):
        self.trace.append(("bounce", iface))

    def pin_host_route(self, host_ip, dev, gw):
        self.trace.append(("pin", host_ip, dev, gw))
        return True

    def unpin_host_route(self, host_ip):
        self.trace.append(("unpin", host_ip))

    def ip_route_replace_multipath(self, nexthops):
        self.trace.append(("default", tuple(tuple(h) for h in nexthops)))

    def ensure_firewall(self, ifaces, *, force=False, **_kw):
        self.trace.append(("firewall", tuple(ifaces), force))

    def set_wg_persistent_keepalive(self, iface, peer, seconds):
        self.trace.append(("keepalive", iface, seconds))

    def run(self, args, **_kw):
        self.trace.append(("run", tuple(args)))
        return subprocess.CompletedProcess(args, 0, stdout="", stderr="")

    # -- reads: scripted -------------------------------------------------
    def link_gateway(self, iface):
        return self.gateways.get(iface)

    def link_has_default(self, iface):
        return iface in self.gateways

    def link_is_up(self, iface):
        return iface in self.up

    def wg_tunnel_evidence(self, iface):
        return (5.0, 4096) if iface in self.up else (None, 0)

    def tunnel_is_carrying(self, iface, **_kw):
        return iface in self.up

    def ping_rtt_ms(self, host, **_kw):
        return 20.0, 0.0

    def links(self) -> list:
        return [
            net.LinkInfo(
                ifname=iface,
                operstate="UP",
                addr_info=[{"family": "inet", "local": f"192.0.2.{10 + i}"}],
                is_wireless=False,
            )
            for i, iface in enumerate(sorted(self.gateways))
        ]

    def install(self, monkeypatch) -> None:
        for name in (
            "write_wg_config",
            "wg_quick_up",
            "wg_quick_down",
            "pin_link_table",
            "ip_rule_ensure",
            "resolve_host",
            "netifd_renew",
            "netifd_bounce",
            "pin_host_route",
            "unpin_host_route",
            "ip_route_replace_multipath",
            "ensure_firewall",
            "set_wg_persistent_keepalive",
            "link_gateway",
            "link_has_default",
            "link_is_up",
            "wg_tunnel_evidence",
            "tunnel_is_carrying",
            "ping_rtt_ms",
        ):
            monkeypatch.setattr(net, name, getattr(self, name))
        monkeypatch.setattr(net, "run", self.run)
        monkeypatch.setattr(net, "run_or_dry", self.run)
        monkeypatch.setattr(net, "dry_run", lambda: False)
        monkeypatch.setattr(net, "list_links", self.links)
        monkeypatch.setattr(net, "wan_gateways", lambda: dict(self.gateways))
        monkeypatch.setattr(net, "wg_peer_endpoint", lambda iface: None)
        monkeypatch.setattr(net, "lan_home_endpoint", lambda *a, **k: None)
        monkeypatch.setattr(net, "foreign_default_route_exists", lambda *a, **k: False)
        monkeypatch.setattr(net, "wifi_ssid", lambda iface: None)
        monkeypatch.setattr(wifi, "auto_join_configured", lambda *a, **k: None)
        # The resolver watchdog and the provider lookup ask over real sockets;
        # the first waits two seconds for an answer that never comes here.
        monkeypatch.setattr(net, "resolver_query_answers", lambda *a, **k: True)
        monkeypatch.setattr(isp.DNSClient, "query", lambda *a, **k: [])
        monkeypatch.setattr(agent_mod.time, "monotonic", lambda: self.now)

        real_exists = Path.exists

        def exists(path):
            s = str(path)
            if s.startswith("/sys/class/net/"):
                return s.rsplit("/", 1)[-1] in self.up
            return real_exists(path)

        monkeypatch.setattr(Path, "exists", exists)

    def take(self, *kinds: str) -> list[tuple]:
        """The tunnel and route effects since the last take, in order."""
        out = [t for t in self.trace if not kinds or t[0] in kinds]
        self.trace.clear()
        return out


TUNNEL_EFFECTS = (
    "conf",
    "up",
    "down",
    "table",
    "rule",
    "resolve",
    "renew",
    "bounce",
    "pin",
    "default",
    "firewall",
)


class _Stats:
    def __init__(self) -> None:
        self.delivered = 0
        self.delivered_bytes = 0


class _Reassembler:
    def __init__(self) -> None:
        self.stats = _Stats()


class FakeTransport:
    """Just enough transport for a packet tick: every leg alive and answering."""

    def __init__(self) -> None:
        self.reassembler = _Reassembler()
        self.links: dict[int, Any] = {}
        self.weights: dict[int, int] = {}
        self.health: dict[int, bool] = {}

    def link_rtt_ms(self, pid):
        return 25.0

    def link_loss_pct(self, pid):
        return 0.0

    def link_loss_resolution_pct(self, pid):
        return 1.0

    def link_rx_age_s(self, pid):
        return 0.1

    def link_alive(self, pid):
        return True

    def link_has_ever_answered(self, pid):
        return True

    def link_is_silent(self, pid):
        return False

    def link_bytes(self):
        return {pid: (100_000, 50_000) for pid in self.links}

    def add_link(self, endpoint, *args, **kw):
        self.links[getattr(endpoint, "path_id", len(self.links))] = endpoint

    def remove_link(self, pid):
        self.links.pop(pid, None)

    def set_link_weight(self, pid, weight):
        self.weights[pid] = weight

    def set_link_health(self, pid, healthy):
        self.health[pid] = healthy

    def set_link_rtt_ms(self, pid, rtt_ms):
        pass

    def set_weights(self, weights):
        self.weights.update(weights)

    def send_keepalives(self):
        pass

    def set_probe_interval_s(self, *_a, **_k):
        pass

    def stats_dict(self):
        return {"delivered": self.reassembler.stats.delivered}

    def close(self):
        pass


def _agent(tmp_path, monkeypatch, datapath: str) -> tuple[BondAgent, HostWorld]:
    monkeypatch.delenv("DD_API_KEY", raising=False)
    world = HostWorld()
    world.install(monkeypatch)
    agent = BondAgent(_cfg(tmp_path, datapath))
    agent.prepare_dirs()
    agent.leg_roster.host = MemoryRosterHost(links=world.links(), gateways=world.gateways)
    agent._home_ip = HOME_IP
    agent._home_ip_at = world.now
    return agent, world


def _legs(agent: BondAgent) -> list[tuple]:
    return [(p.name, p.interface, p.wg_iface, p.state, p.last_error) for p in agent.paths]


UP, DOWN, DEGRADED = PathState.UP, PathState.DOWN, PathState.DEGRADED
TABLE, MARK = 100, 25600


def _route_leg(i: int, *, up: bool = False, gateway: str | None = None) -> list[tuple]:
    """One leg's share of a route-mode tunnel pass: conf, bring-up, pin."""
    out: list[tuple] = [("conf", f"pb{i}", f"{HOME_IP}:{51900 + i}", MARK + i)]
    if up:
        out.append(("up", f"pb{i}", f"198.51.100.{210 + i}/32", 1400 + i))
    out.append(("table", TABLE + i, f"eth{i}", gateway))
    if gateway is not None:
        out += [("rule", MARK + i, TABLE + i), ("resolve", HOME_IP)]
    return out


def _route_pass(*, up: bool = False, eth1: str | None = GATEWAYS["eth1"]) -> list[tuple]:
    return _route_leg(0, up=up, gateway=GATEWAYS["eth0"]) + _route_leg(1, up=up, gateway=eth1)


BOTH_UP = [
    ("leg0", "eth0", "pb0", UP, None),
    ("leg1", "eth1", "pb1", UP, None),
]
BOTH_HOPS = (("pb0", 168), ("pb1", 168))


def test_route_tick_builds_pins_and_routes_each_leg_in_order(tmp_path, monkeypatch):
    agent, world = _agent(tmp_path, monkeypatch, "route")

    agent.loop_once()
    assert world.take(*TUNNEL_EFFECTS) == _route_pass(up=True) + [
        # The firewall opens BEFORE the route points at the tunnels.
        ("firewall", ("pb0", "pb1"), True),
        ("default", BOTH_HOPS),
    ]
    assert _legs(agent) == BOTH_UP

    # Steady state: configs are rewritten and pins re-asserted, but nothing is
    # re-upped and the unchanged route is not replaced.
    world.now += 1
    agent.loop_once()
    assert world.take(*TUNNEL_EFFECTS) == _route_pass() + [("firewall", ("pb0", "pb1"), False)]
    assert _legs(agent) == BOTH_UP
    assert agent._last_hops == list(BOTH_HOPS)


def test_route_tick_heals_a_lost_gateway_renew_first_then_bounce(tmp_path, monkeypatch):
    agent, world = _agent(tmp_path, monkeypatch, "route")
    agent.loop_once()
    world.take()
    del world.gateways["eth1"]

    steady = [("firewall", ("pb0", "pb1"), False)]
    seen = []
    for dt in (1, 1, 40, 1, 40):
        world.now += dt
        agent.loop_once()
        seen.append(world.take(*TUNNEL_EFFECTS))
    no_heal = _route_pass(eth1=None) + steady
    assert seen == [
        _route_pass(eth1=None) + [("renew", "eth1")] + steady,
        no_heal,
        _route_pass(eth1=None) + [("bounce", "eth1")] + steady,
        no_heal,
        _route_pass(eth1=None) + [("renew", "eth1")] + steady,
    ]
    assert _legs(agent) == BOTH_UP


def test_uplink_loss_withdraws_at_once_and_renews_under_a_cooldown(tmp_path, monkeypatch):
    agent, world = _agent(tmp_path, monkeypatch, "route")
    agent.loop_once()
    world.take()
    world.now += 1

    agent._on_uplink_addr_loss("eth0")
    assert world.take(*TUNNEL_EFFECTS) == [("default", (("pb1", 168),))]
    assert _legs(agent) == [
        ("leg0", None, "pb0", DOWN, "uplink eth0 lost its address"),
        ("leg1", "eth1", "pb1", UP, None),
    ]

    agent._on_uplink_route_loss("eth1")
    assert world.take(*TUNNEL_EFFECTS) == [("default", ()), ("renew", "eth1")]
    assert _legs(agent)[1] == ("leg1", None, "pb1", DOWN, "uplink eth1 lost its default route")

    # A second loss inside the cooldown neither reroutes nor renews again.
    agent._on_uplink_route_loss("eth1")
    assert world.take(*TUNNEL_EFFECTS) == []

    # The next tick rebinds both legs and puts the full route back.
    world.now += 1
    agent.loop_once()
    assert world.take(*TUNNEL_EFFECTS) == _route_pass() + [
        ("firewall", ("pb0", "pb1"), False),
        ("default", BOTH_HOPS),
    ]
    assert _legs(agent) == BOTH_UP


PACKET_UP = [
    ("leg0", "eth0", None, UP, None),
    ("leg1", "eth1", None, UP, None),
]
UPLINKS = ("run", ("ubus", "call", "network.interface", "dump"))
TC_SHOW = ("run", ("tc", "qdisc", "show", "dev", PACKET_IFACE))
PROVER_ROUTE = ("run", ("ip", "route", "replace", "198.51.100.200/32", "dev", PACKET_IFACE))
HOME_PIN = ("pin", HOME_IP, "eth0", GATEWAYS["eth0"])
PACKET_CONF = ("conf", PACKET_IFACE, "127.0.0.1:51830", None)


def _packet_agent(tmp_path, monkeypatch) -> tuple[BondAgent, HostWorld, FakeTransport]:
    agent, world = _agent(tmp_path, monkeypatch, "packet")
    transport = FakeTransport()
    agent._transport = transport
    return agent, world, transport


def _deliver(agent: BondAgent, world: HostWorld, transport: FakeTransport) -> None:
    """One second of bulk delivery, and the prover's large ping answered (#704)."""
    world.now += 1
    agent._record_bulk_ping(True)
    transport.reassembler.stats.delivered += 50
    transport.reassembler.stats.delivered_bytes += 200_000


def test_packet_tick_proves_delivery_before_it_routes(tmp_path, monkeypatch):
    agent, world, transport = _packet_agent(tmp_path, monkeypatch)
    effects = (*TUNNEL_EFFECTS, "run")

    agent.loop_once()
    assert world.take(*effects) == [
        # What netifd knows of each uplink, before the tunnel is touched (#795).
        UPLINKS,
        UPLINKS,
        PACKET_CONF,
        ("up", PACKET_IFACE, "198.51.100.210/32", 1383),
        # A new link gets the operator's shaper back.
        TC_SHOW,
        ("run", ("uci", "-q", "get", f"sqm.{PACKET_IFACE}.enabled")),
        # The prover's route exists before any default route does.
        PROVER_ROUTE,
        # The home pin goes in BEFORE the route decision, every time.
        HOME_PIN,
        # Nothing delivered yet: no route through the tunnel.
        ("default", ()),
        TC_SHOW,
    ]
    assert _legs(agent) == [
        ("leg0", "eth0", None, DEGRADED, "awaiting transport"),
        ("leg1", "eth1", None, DEGRADED, "awaiting transport"),
    ]
    assert sorted(transport.links) == [0, 1]
    assert transport.weights == {0: 32, 1: 32}

    _deliver(agent, world, transport)
    agent.loop_once()
    assert world.take(*effects) == [
        ("firewall", (PACKET_IFACE,), True),
        ("default", ((PACKET_IFACE, 1),)),
        TC_SHOW,
    ]
    assert _legs(agent) == PACKET_UP
    assert transport.weights == {0: 168, 1: 168}

    # Steady state: the conf, the tunnel, the prover route and the pin are all
    # left alone.
    _deliver(agent, world, transport)
    agent.loop_once()
    assert world.take(*effects) == [("firewall", (PACKET_IFACE,), False), TC_SHOW]
    assert _legs(agent) == PACKET_UP


def test_packet_uplink_loss_forgets_the_pin_and_repins_before_rerouting(tmp_path, monkeypatch):
    agent, world, transport = _packet_agent(tmp_path, monkeypatch)
    for _ in range(3):
        agent.loop_once()
        _deliver(agent, world, transport)
    world.take()

    agent._on_uplink_addr_loss("eth1")
    assert world.take(*TUNNEL_EFFECTS, "run") == [HOME_PIN]
    assert _legs(agent) == [
        ("leg0", "eth0", None, UP, None),
        ("leg1", None, None, DOWN, "uplink eth1 lost its address"),
    ]

    world.now += 1
    agent.loop_once()
    assert world.take(*TUNNEL_EFFECTS, "run") == [("firewall", (PACKET_IFACE,), False), TC_SHOW]
    assert _legs(agent) == PACKET_UP


def test_stopping_the_transport_forgets_the_packet_tunnel_memo(tmp_path, monkeypatch):
    agent, world, transport = _packet_agent(tmp_path, monkeypatch)
    for _ in range(3):
        agent.loop_once()
        _deliver(agent, world, transport)
    world.take()

    agent.stop_transport()
    agent._transport = transport
    agent.loop_once()
    # The tunnel is still up, so it is not re-upped, but everything it
    # remembered is re-asserted: conf, prover route, home pin. The new stream
    # has proven nothing, so the default route is taken away (#704).
    assert world.take(*TUNNEL_EFFECTS, "run") == [
        PACKET_CONF,
        PROVER_ROUTE,
        HOME_PIN,
        ("default", ()),
        TC_SHOW,
    ]
    assert _legs(agent) == PACKET_UP

    _deliver(agent, world, transport)
    agent.loop_once()
    assert world.take(*TUNNEL_EFFECTS) == [
        ("firewall", (PACKET_IFACE,), False),
        ("default", ((PACKET_IFACE, 1),)),
    ]


def test_a_new_home_address_is_pinned_before_the_old_route_goes(tmp_path, monkeypatch):
    agent, world, transport = _packet_agent(tmp_path, monkeypatch)
    for _ in range(2):
        agent.loop_once()
        _deliver(agent, world, transport)
    world.take()

    agent._home_ip = NEW_HOME_IP
    agent._pin_packet_endpoint(allow_resolve=False)
    assert world.take(*TUNNEL_EFFECTS, "unpin", "run") == [
        ("pin", NEW_HOME_IP, "eth0", GATEWAYS["eth0"]),
        ("unpin", HOME_IP),
    ]
    assert agent._pinned_home_routes == [NEW_HOME_IP]

    # Nothing is left to do the second time.
    agent._pin_packet_endpoint(allow_resolve=False)
    assert world.take(*TUNNEL_EFFECTS, "unpin", "run") == []


def test_a_held_tunnel_gets_its_conf_and_nothing_else(tmp_path, monkeypatch):
    agent, world, _transport = _packet_agent(tmp_path, monkeypatch)
    monkeypatch.setattr(agent, "_a_leg_carries", lambda: False)
    agent._hold_tunnel_until = world.now + 5

    agent.ensure_tunnels()
    assert world.take(*TUNNEL_EFFECTS) == [PACKET_CONF]
    world.now += 4
    agent.ensure_tunnels()
    assert world.take(*TUNNEL_EFFECTS) == []

    # The limit is over: the tunnel starts, with a leg or without one.
    world.now += 1
    agent.ensure_tunnels()
    assert world.take(*TUNNEL_EFFECTS) == [("up", PACKET_IFACE, "198.51.100.210/32", 1383)]
    assert agent._hold_tunnel_until == 0.0


def test_a_route_mode_pass_forgets_the_packet_tunnel_memo(tmp_path, monkeypatch):
    agent, world, transport = _packet_agent(tmp_path, monkeypatch)
    for _ in range(3):
        agent.loop_once()
        _deliver(agent, world, transport)
    world.take()

    agent.config.policy.datapath = Datapath.ROUTE
    agent.ensure_tunnels()
    world.take()
    agent.config.policy.datapath = Datapath.PACKET
    agent.ensure_tunnels()
    agent._pin_packet_endpoint(allow_resolve=False)
    assert world.take(*TUNNEL_EFFECTS, "run") == [
        # The per-leg tunnels route mode just built are torn down first.
        ("down", "pb0"),
        ("down", "pb1"),
        PACKET_CONF,
        PROVER_ROUTE,
        HOME_PIN,
    ]
