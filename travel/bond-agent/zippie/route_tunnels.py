"""Reconcile each route-mode WireGuard tunnel and its private routing table."""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Protocol

from zippie import net, tunnel
from zippie.models import AgentConfig, PathRuntime, PathState

log = logging.getLogger("zippie.agent")


@dataclass(frozen=True)
class TunnelReady:
    """A tunnel successfully reconciled and ready for endpoint pinning."""

    endpoint: str
    path: PathRuntime
    index: int


@dataclass(frozen=True)
class PinResult:
    """Outcome of pinning one tunnel to its uplink."""

    interface: str | None
    pinned: bool
    gateway: str | None = None


@dataclass(frozen=True)
class UplinkLoss:
    """Paths withdrawn after an uplink address or default-route loss."""

    interface: str
    route_lost: bool
    paths: tuple[PathRuntime, ...]


class RouteTunnelHost(Protocol):
    """Filesystem, WireGuard, routing, and recovery operations used by a tick."""

    def write_config(self, conf: Path, **settings: Any) -> None: ...
    def bring_up(self, conf: Path, iface: str, *, address: str | None, mtu: int) -> bool: ...
    def config_exists(self, conf: Path) -> bool: ...
    def dry_run(self) -> bool: ...
    def bring_down(self, conf: Path, iface: str | None) -> None: ...
    def gateway(self, iface: str) -> str | None: ...
    def pin_table(self, table: int, iface: str, gateway: str | None) -> bool: ...
    def ensure_rule(self, mark: int, table: int) -> None: ...
    def resolve_endpoint(self, endpoint: str) -> None: ...
    def monotonic(self) -> float: ...
    def has_default(self, iface: str) -> bool: ...
    def renew(self, iface: str) -> None: ...
    def bounce(self, iface: str) -> None: ...
    def install_packet_route(self, tunnel_ip: str) -> None: ...
    def pin_packet_endpoint(self, endpoint: str, iface: str, gateway: str | None) -> bool: ...


class NetRouteTunnelHost:
    """Call the existing host primitives when the agent reconciles a leg."""

    def write_config(self, conf: Path, **settings: Any) -> None:
        net.write_wg_config(str(conf), **settings)

    def bring_up(self, conf: Path, iface: str, *, address: str | None, mtu: int) -> bool:
        return tunnel.bring_up_if_needed(conf, iface, address=address, mtu=mtu)

    def config_exists(self, conf: Path) -> bool:
        return conf.exists()

    def dry_run(self) -> bool:
        return net.dry_run()

    def bring_down(self, conf: Path, iface: str | None) -> None:
        net.wg_quick_down(str(conf), iface)

    def gateway(self, iface: str) -> str | None:
        return net.link_gateway(iface)

    def pin_table(self, table: int, iface: str, gateway: str | None) -> bool:
        return net.pin_link_table(table, iface, gateway)

    def ensure_rule(self, mark: int, table: int) -> None:
        net.ip_rule_ensure(mark, table)

    def resolve_endpoint(self, endpoint: str) -> None:
        net.resolve_host(endpoint)

    def monotonic(self) -> float:
        return time.monotonic()

    def has_default(self, iface: str) -> bool:
        return net.link_has_default(iface)

    def renew(self, iface: str) -> None:
        net.netifd_renew(iface)

    def bounce(self, iface: str) -> None:
        net.netifd_bounce(iface)

    def install_packet_route(self, tunnel_ip: str) -> None:
        net.run_or_dry(["ip", "route", "replace", f"{tunnel_ip}/32", "dev", "pbz0"], check=False)

    def pin_packet_endpoint(self, endpoint: str, iface: str, gateway: str | None) -> bool:
        return net.pin_host_route(endpoint, iface, gateway)


class MemoryRouteTunnelHost:
    """In-memory lifecycle adapter with an ordered trace of host effects."""

    def __init__(self, *, dry_run: bool = False) -> None:
        self.is_dry_run = dry_run
        self.now = 0.0
        self.gateways: dict[str, str | None] = {}
        self.pinnable_links: set[str] = set()
        self.links_with_default: set[str] = set()
        self.configs: set[Path] = set()
        self.up_interfaces: set[str] = set()
        self.trace: list[tuple] = []

    def write_config(self, conf: Path, **settings: Any) -> None:
        self.trace.append(("conf", conf.stem))
        if not self.is_dry_run:
            self.configs.add(conf)

    def bring_up(self, conf: Path, iface: str, *, address: str | None, mtu: int) -> bool:
        if not self.is_dry_run and iface not in self.up_interfaces:
            self.up_interfaces.add(iface)
            self.trace.append(("up", iface))
            return True
        return False

    def config_exists(self, conf: Path) -> bool:
        return conf in self.configs

    def dry_run(self) -> bool:
        return self.is_dry_run

    def bring_down(self, conf: Path, iface: str | None) -> None:
        self.trace.append(("down", iface))
        if not self.is_dry_run and iface is not None:
            self.up_interfaces.discard(iface)

    def gateway(self, iface: str) -> str | None:
        return self.gateways.get(iface)

    def pin_table(self, table: int, iface: str, gateway: str | None) -> bool:
        self.trace.append(("table", table, iface, gateway))
        return iface in self.pinnable_links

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

    def install_packet_route(self, tunnel_ip: str) -> None:
        self.trace.append(("packet-route", tunnel_ip))

    def pin_packet_endpoint(self, endpoint: str, iface: str, gateway: str | None) -> bool:
        self.trace.append(("packet-pin", endpoint, iface, gateway))
        return iface in self.pinnable_links


class RouteTunnels:
    """Own the route-mode tunnel lifecycle and the control tick's heal ladder."""

    def __init__(
        self,
        config: AgentConfig,
        *,
        heal_cooldown_s: float,
        host: RouteTunnelHost | None = None,
    ) -> None:
        self.config = config
        self.heal_cooldown_s = heal_cooldown_s
        self.host: RouteTunnelHost = NetRouteTunnelHost() if host is None else host
        self.heal_state: dict[str, dict] = {}
        self._route_renew_at: dict[str, float] = {}

    def ensure_leg(
        self,
        idx: int,
        path: PathRuntime,
        endpoint: str,
        *,
        wg_iface: str,
        conf_path: Callable[[PathRuntime], Path],
        tear_down: Callable[[PathRuntime], None],
    ) -> TunnelReady | None:
        # Give the leg a stable name even when it cannot be built this tick.
        path.wg_iface = wg_iface
        # Per-leg keys and addresses take priority over the legacy pair.
        private_key = path.config.private_key or self.config.private_key
        address = path.config.address_cidr or self.config.home.address_cidr
        if not private_key or not address:
            path.state = PathState.DOWN
            path.last_error = "missing per-path WireGuard key/address (re-import client bundle)"
            return None
        if not path.interface:
            # The old tunnel would keep a socket on a link no longer owned.
            tear_down(path)
            path.state = PathState.DOWN
            return None

        conf = conf_path(path)
        self._write_config(conf, idx, path, endpoint, private_key, address)
        try:
            # Native bring-up needs the leg's own address, even when the
            # config used the fallback. Borrowing one can mask a dead peer.
            self.host.bring_up(
                conf, wg_iface, address=path.config.address_cidr or None, mtu=path.config.mtu
            )
        except net.NetError as exc:
            path.last_error = str(exc)
            path.state = PathState.DOWN
            log.error("wg up failed for %s: %s", path.name, exc)
            return None
        return TunnelReady(endpoint, path, idx)

    def _write_config(
        self, conf: Path, idx: int, path: PathRuntime, endpoint: str, private_key: str, address: str
    ) -> None:
        home = self.config.home
        # Only the first leg may install DNS. The agent owns the routes;
        # wg-quick must not install competing routes in the main table.
        self.host.write_config(
            conf,
            private_key=private_key,
            address=address,
            dns=home.dns if idx == 0 else [],
            peer_public_key=home.server_public_key,
            endpoint=f"{endpoint}:{path.port or home.ports[0]}",
            allowed_ips=home.allowed_ips,
            keepalive=home.persistent_keepalive,
            mtu=path.config.mtu,
            table="off",
            fwmark=self.config.fwmark_base + idx,
        )

    def pin_endpoint(self, ready: TunnelReady) -> PinResult:
        """Pin this leg's encrypted traffic to its own uplink by mark."""
        endpoint, path, idx = ready.endpoint, ready.path, ready.index
        if not path.interface:
            return PinResult(None, False)
        mark = self.config.fwmark_base + idx
        table = self.config.table_base + idx
        gateway = self.host.gateway(path.interface)
        if not self.host.pin_table(table, path.interface, gateway):
            path.last_error = (
                f"no route in table {table} for {path.interface} (gateway {gateway or 'not found'})"
            )
            return PinResult(path.interface, False, gateway)
        self.host.ensure_rule(mark, table)
        try:
            self.host.resolve_endpoint(endpoint)
        except net.NetError as exc:
            path.last_error = str(exc)
            return PinResult(path.interface, False, gateway)
        return PinResult(path.interface, True, gateway)

    def heal_uplink(self, result: PinResult) -> None:
        """Try renew first, then bounce after cooldown if the route is still gone."""
        iface = result.interface
        if iface is None:
            return
        now = self.host.monotonic()
        state = self.heal_state.setdefault(iface, {"stage": 0, "at": 0.0})
        if self.host.has_default(iface):
            self.heal_state.pop(iface, None)
            return
        if now - state["at"] < self.heal_cooldown_s:
            return
        state["at"] = now
        if state["stage"] == 0:
            state["stage"] = 1
            self.host.renew(iface)
        else:
            state["stage"] = 0
            self.host.bounce(iface)

    def withdraw_uplink(
        self,
        paths: list[PathRuntime],
        iface: str,
        *,
        route_lost: bool,
        forget_activity: Callable[[str], None],
    ) -> UplinkLoss:
        """Withdraw paths bound to a lost uplink and return the affected set."""
        affected = tuple(
            path
            for path in paths
            if path.interface == iface and (not route_lost or path.state != PathState.DOWN)
        )
        reason = "default route" if route_lost else "address"
        for path in affected:
            path.interface = None
            path.state = PathState.DOWN
            path.effective_weight = 0
            path.rtt_ms = None
            path.loss_pct = 100.0
            path.last_error = f"uplink {iface} lost its {reason}"
            if route_lost and path.wg_iface:
                forget_activity(path.wg_iface)
        return UplinkLoss(iface, route_lost, affected)

    def renew_lost_route(self, loss: UplinkLoss) -> bool:
        """Request one cooldown-guarded renew for a route-loss event."""
        if not loss.route_lost or not loss.paths:
            return False
        now = self.host.monotonic()
        previous = self._route_renew_at.get(loss.interface, float("-inf"))
        if now - previous < self.heal_cooldown_s:
            return False
        self._route_renew_at[loss.interface] = now
        self.host.renew(loss.interface)
        return True

    def ensure_packet_tunnel(
        self,
        conf: Path,
        *,
        address: str,
        mtu: int,
        tunnel_ip: str,
        settings: dict[str, Any],
    ) -> bool:
        """Create the virtual tunnel and its evidence route through the host seam."""
        self.host.write_config(conf, **settings)
        started = self.host.bring_up(conf, "pbz0", address=address, mtu=mtu)
        self.host.install_packet_route(tunnel_ip)
        return bool(started)

    def pin_packet_endpoint(
        self, endpoint: str, path: PathRuntime, gateway: str | None
    ) -> PinResult:
        """Pin packet-mode transport traffic to its selected physical uplink."""
        if not path.interface:
            return PinResult(None, False)
        pinned = self.host.pin_packet_endpoint(endpoint, path.interface, gateway)
        return PinResult(path.interface, pinned, gateway)

    def tear_down(self, conf: Path, iface: str | None) -> None:
        if self.host.config_exists(conf) or self.host.dry_run():
            self.host.bring_down(conf, iface)
