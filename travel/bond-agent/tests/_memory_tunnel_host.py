"""The in-memory TunnelHost (#375). It lives with the tests: a router never runs it."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Optional, Sequence

from zippie import net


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

    def unpin_host_route(self, host_ip: str) -> None:
        self.trace.append(("unpin", host_ip))

    def replace_route(self, route: Sequence[str]) -> bool:
        self.trace.append(("route", tuple(route)))
        return tuple(route) not in self.refused_routes
