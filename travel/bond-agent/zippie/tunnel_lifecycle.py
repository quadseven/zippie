"""The bond tick's tunnel lifecycle, behind one host seam (#375).

Route mode builds one WireGuard tunnel per leg and pins each to its uplink
(RouteTunnels). Packet mode builds ONE tunnel pointed at the local transport,
installs the prover's route through it, and keeps the home address pinned
off it. Either way an uplink can lose its address or its default route
between ticks, and the kernel monitor thread withdraws the legs riding it at
once.

All of that used to live inline in BondAgent, coupled through agent fields
that the tick, stop_transport and the monitor thread each reset behind one
another's backs. It lives here now, and every host effect goes through one
TunnelHost: NetTunnelHost on a router, MemoryTunnelHost in a test. The tick
gets an explicit result back from each step (TunnelPass, PacketTunnelResult,
Withdrawal) and hands it on, instead of leaving a field set for a later step
to find.

Policy stays with the agent: which leg carries, which nexthops to install,
what to tell telemetry. This module only owns the tunnels and their memo.
"""

from __future__ import annotations

import hashlib
import logging
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Iterable, Optional, Protocol, Sequence

from zippie import net, tunnel
from zippie.models import AgentConfig, Datapath, PathRuntime, PathState
from zippie.route_tunnels import NetRouteTunnelHost, RouteTunnelHost, RouteTunnels

log = logging.getLogger("zippie.agent")


class TunnelHost(RouteTunnelHost, Protocol):
    """Every host operation the tunnel lifecycle needs, route and packet mode."""

    def start(self, conf: Path, iface: str, *, address: Optional[str], mtu: int) -> bool: ...
    def pin_host_route(self, host_ip: str, iface: str, gateway: Optional[str]) -> bool: ...
    def replace_route(self, route: Sequence[str]) -> bool: ...


class NetTunnelHost(NetRouteTunnelHost):
    """The real adapter: the existing net and tunnel primitives."""

    def start(self, conf: Path, iface: str, *, address: Optional[str], mtu: int) -> bool:
        return tunnel.bring_up_if_needed(conf, iface, address=address, mtu=mtu)

    def pin_host_route(self, host_ip: str, iface: str, gateway: Optional[str]) -> bool:
        return net.pin_host_route(host_ip, iface, gateway)

    def replace_route(self, route: Sequence[str]) -> bool:
        proc = net.run_or_dry(["ip", "route", "replace", *route], check=False)
        return proc is None or proc.returncode == 0


class MemoryTunnelHost:
    """The in-memory adapter: simulated host state and an ordered effect trace.

    Read on every call, so changing a field between ticks is the host
    changing underneath the agent. `trace` records each effect in order.
    """

    def __init__(self, *, dry_run: bool = False) -> None:
        self.is_dry_run = dry_run
        self.now = 0.0
        self.gateways: dict[str, Optional[str]] = {}
        self.links_with_default: set[str] = set()
        self.configs: set[Path] = set()
        self.up_interfaces: set[str] = set()
        self.failing_starts: dict[str, net.NetError] = {}
        self.refused_routes: set[tuple[str, ...]] = set()
        self.trace: list[tuple] = []

    def write_config(self, conf: Path, **settings: Any) -> None:
        self.trace.append(("conf", conf.stem, settings.get("endpoint"), settings.get("fwmark")))
        if not self.is_dry_run:
            self.configs.add(conf)

    def start(self, conf: Path, iface: str, *, address: Optional[str], mtu: int) -> bool:
        if self.is_dry_run or iface in self.up_interfaces:
            return False
        if iface in self.failing_starts:
            raise self.failing_starts[iface]
        self.up_interfaces.add(iface)
        self.trace.append(("up", iface, address, mtu))
        return True

    def bring_up(self, conf: Path, iface: str, *, address: Optional[str], mtu: int) -> None:
        self.start(conf, iface, address=address, mtu=mtu)

    def config_exists(self, conf: Path) -> bool:
        return conf in self.configs

    def dry_run(self) -> bool:
        return self.is_dry_run

    def bring_down(self, conf: Path, iface: Optional[str]) -> None:
        self.trace.append(("down", iface))
        if not self.is_dry_run and iface is not None:
            self.up_interfaces.discard(iface)

    def gateway(self, iface: str) -> Optional[str]:
        return self.gateways.get(iface)

    def pin_table(self, table: int, iface: str, gateway: Optional[str]) -> bool:
        self.trace.append(("table", table, iface, gateway))
        return gateway is not None

    def ensure_rule(self, mark: int, table: int) -> None:
        self.trace.append(("rule", mark, table))

    def resolve_endpoint(self, endpoint: str) -> None:
        self.trace.append(("resolve", endpoint))

    def monotonic(self) -> float:
        return self.now

    def has_default(self, iface: str) -> bool:
        return iface in self.links_with_default

    def renew(self, iface: str) -> None:
        self.trace.append(("renew", iface))

    def bounce(self, iface: str) -> None:
        self.trace.append(("bounce", iface))

    def pin_host_route(self, host_ip: str, iface: str, gateway: Optional[str]) -> bool:
        self.trace.append(("pin", host_ip, iface, gateway))
        return True

    def replace_route(self, route: Sequence[str]) -> bool:
        self.trace.append(("route", tuple(route)))
        return tuple(route) not in self.refused_routes


@dataclass(frozen=True)
class PacketTunnelSpec:
    """Everything the single packet-mode tunnel is built from, decided by the agent."""

    conf: Path
    iface: str
    private_key: str
    address: str
    mtu: int
    #: The local transport the tunnel's peer points at, as host:port.
    endpoint: str
    dns: Any
    peer_public_key: str
    allowed_ips: Any
    keepalive: int
    #: The prover's route through the tunnel, as `ip route replace` arguments.
    prover_route: tuple[str, ...]

    def params(self) -> tuple:
        """What decides whether the conf on disk is still right.

        A digest, so the memo never holds the private key itself.
        """
        return (
            str(self.conf),
            hashlib.sha256(self.private_key.encode()).hexdigest(),
            self.address,
            tuple(self.dns) if isinstance(self.dns, list) else self.dns,
            self.peer_public_key,
            self.endpoint,
            tuple(self.allowed_ips) if isinstance(self.allowed_ips, list) else self.allowed_ips,
            self.keepalive,
            self.mtu,
        )


@dataclass(frozen=True)
class PacketTunnelResult:
    """What one packet-mode ensure did."""

    #: The interface was created this pass, so anything attached to the old
    #: link (the shaper) is gone and the home pin was forgotten.
    started: bool
    #: The prover's route is installed as of this pass.
    prover_route: bool


class PacketTunnel:
    """The single packet-mode tunnel, its prover route and the home pin.

    The memo is what keeps a steady-state tick from rewriting the conf,
    replacing the prover route and re-pinning the home address every second.
    It is one object's state now: ensure forgets the pin when the tunnel is
    rebuilt, and the uplink-loss path asks this object to forget it too.
    """

    def __init__(self, host: TunnelHost) -> None:
        self.host = host
        self.wg_params: Optional[tuple] = None
        self.prover_route: Optional[tuple[str, ...]] = None
        self.pinned: Optional[tuple[str, str, Optional[str]]] = None
        self.nexthop: Optional[tuple[str, int]] = None

    def forget(self) -> None:
        """Forget the conf, the prover route and the pin: the next pass re-asserts all three."""
        self.wg_params = None
        self.prover_route = None
        self.pinned = None

    def forget_pin_via(self, iface: str, *, withdrew: bool) -> None:
        """Forget the home pin when a withdrawal touched it.

        Always when legs were withdrawn (the best leg may have changed), and
        whenever the pin itself rode the interface that was lost.
        """
        if withdrew or (self.pinned is not None and self.pinned[1] == iface):
            self.pinned = None

    def ensure(
        self, spec: PacketTunnelSpec, *, on_started: Callable[[], None]
    ) -> PacketTunnelResult:
        params = spec.params()
        if self.wg_params != params or (
            not self.host.dry_run() and not self.host.config_exists(spec.conf)
        ):
            self.host.write_config(
                spec.conf,
                private_key=spec.private_key,
                address=spec.address,
                dns=spec.dns,
                peer_public_key=spec.peer_public_key,
                endpoint=spec.endpoint,
                allowed_ips=spec.allowed_ips,
                keepalive=spec.keepalive,
                mtu=spec.mtu,
                table="off",
                fwmark=None,
            )
            self.wg_params = params
        try:
            started = self.host.start(spec.conf, spec.iface, address=spec.address, mtu=spec.mtu)
        except net.NetError as exc:
            self.forget()
            log.error("packet-mode tunnel %s failed to come up: %s", spec.iface, exc)
            raise
        if started:
            self.prover_route = None
            self.pinned = None
            # Only here, and only after the interface was actually created:
            # what is attached to a link does not survive the link.
            on_started()
        # The prover must reach the far tunnel address BEFORE the default
        # route exists. A /32 for it via the tunnel device routes nothing a
        # client uses, so it is safe at any time.
        if started or self.prover_route != spec.prover_route:
            if self.host.replace_route(spec.prover_route):
                self.prover_route = spec.prover_route
        # ON CHANGE ONLY (#87): that the nexthop exists is the design; that it
        # MOVED is news.
        port = int(spec.endpoint.rsplit(":", 1)[1])
        nexthop = (spec.iface, port)
        if self.nexthop != nexthop:
            log.info("packet mode: %s -> 127.0.0.1:%s (one virtual path)", spec.iface, port)
            self.nexthop = nexthop
        return PacketTunnelResult(
            started=started, prover_route=self.prover_route == spec.prover_route
        )

    def pin_host_route(self, home_ip: str, iface: str, gateway: Optional[str]) -> bool:
        """Pin the home address off the tunnel via `iface`, once per change of target."""
        target = (home_ip, iface, gateway)
        if self.pinned == target:
            return True
        if self.host.pin_host_route(home_ip, iface, gateway):
            self.pinned = target
            return True
        log.warning("could not pin %s via %s", home_ip, iface)
        return False


@dataclass(frozen=True)
class Withdrawal:
    """What one uplink-loss event withdrew from the bond."""

    interface: str
    #: "address" or "route": which event the kernel monitor saw.
    cause: str
    legs: tuple[str, ...] = ()
    #: Tunnels whose receive-activity memory must be dropped with the leg.
    forget_activity: tuple[str, ...] = ()

    def __bool__(self) -> bool:
        return bool(self.legs)


_LOSS_ERRORS = {
    "address": "uplink {} lost its address",
    "route": "uplink {} lost its default route",
}


class UplinkLoss:
    """Withdraw the legs riding a lost uplink, and renew it under a cooldown.

    Called from the kernel monitor thread, under the agent's lock for the
    withdrawal itself. The renew cooldown is per interface and separate from
    the tick's heal ladder, so a flapping upstream cannot turn into a DHCP
    renew storm.
    """

    def __init__(self, host: TunnelHost, *, renew_cooldown_s: float) -> None:
        self.host = host
        self.renew_cooldown_s = renew_cooldown_s
        self.renew_last: dict[str, float] = {}

    def withdraw(self, paths: Iterable[PathRuntime], iface: str, cause: str) -> Withdrawal:
        """Mark every leg on `iface` DOWN and interface-less, in one step.

        Clearing `interface` matters as much as the state: a dying link's
        tunnel still reads as carrying for a few seconds, and an
        interface-less leg cannot be resurrected by a probe. A route loss
        withdraws only legs not already DOWN, so a dead leg does not trigger a
        second renew.
        """
        affected = [
            p
            for p in paths
            if p.interface == iface and (cause == "address" or p.state != PathState.DOWN)
        ]
        error = _LOSS_ERRORS[cause].format(iface)
        forget: list[str] = []
        for p in affected:
            p.interface = None
            p.state = PathState.DOWN
            p.effective_weight = 0
            p.rtt_ms = None
            p.loss_pct = 100.0
            p.last_error = error
            if cause == "route" and p.wg_iface:
                forget.append(p.wg_iface)
        return Withdrawal(
            interface=iface,
            cause=cause,
            legs=tuple(p.name for p in affected),
            forget_activity=tuple(forget),
        )

    def renew(self, iface: str) -> bool:
        """Ask netifd to renew `iface` unless it was asked within the cooldown."""
        now = self.host.monotonic()
        if now - self.renew_last.get(iface, -1e9) < self.renew_cooldown_s:
            return False
        self.renew_last[iface] = now
        self.host.renew(iface)
        return True


@dataclass(frozen=True)
class TunnelPass:
    """What ensure_tunnels did this tick, handed to every later step that reads it."""

    datapath: Datapath
    #: Route mode: the home address every leg dialed. Packet mode: None.
    endpoint: Optional[str] = None
    #: Packet mode: what the single tunnel's ensure did. Route mode: None.
    packet: Optional[PacketTunnelResult] = None


class TunnelLifecycle:
    """Route-mode reconcile, packet-mode ensure and pin, and uplink loss, on one host."""

    def __init__(
        self,
        config: AgentConfig,
        *,
        renew_cooldown_s: float,
        host: Optional[TunnelHost] = None,
    ) -> None:
        self.host: TunnelHost = NetTunnelHost() if host is None else host
        self.route = RouteTunnels(config, heal_cooldown_s=renew_cooldown_s, host=self.host)
        self.packet = PacketTunnel(self.host)
        self.uplink = UplinkLoss(self.host, renew_cooldown_s=renew_cooldown_s)

    def use_host(self, host: TunnelHost) -> None:
        """Point every part of the lifecycle at `host` (a test's MemoryTunnelHost)."""
        self.host = host
        self.route.host = host
        self.packet.host = host
        self.uplink.host = host

    def withdraw_uplink(self, paths: Iterable[PathRuntime], iface: str, cause: str) -> Withdrawal:
        """Withdraw the legs on a lost uplink and forget a home pin that rode it."""
        withdrawal = self.uplink.withdraw(paths, iface, cause)
        self.packet.forget_pin_via(iface, withdrew=bool(withdrawal))
        return withdrawal
