from __future__ import annotations

import contextlib
import ipaddress
import json
import logging
import os
import re
import shutil
import subprocess
import threading
import time
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any, Callable, Optional

# Safe, not circular: models imports nothing from this package.
from zippie.models import LanEndpoint

log = logging.getLogger("zippie.net")


class NetError(RuntimeError):
    pass


def which(binary: str) -> str | None:
    return shutil.which(binary)


_SECRET_FLAGS = frozenset({"wifi-sec.psk", "wifi-sec.wep-key0", "password", "private-key"})


def _loggable(args: list[str]) -> str:
    """The command line for a log record, with each secret's value masked.

    nmcli takes the Wi-Fi passphrase as an argument right after its property
    name, so the value following a secret flag is replaced before logging.
    """
    out: list[str] = []
    mask_next = False
    for token in args:
        out.append("***" if mask_next else token)
        mask_next = token in _SECRET_FLAGS
    return " ".join(out)


def run(
    args: list[str],
    *,
    check: bool = True,
    input_text: str | None = None,
    timeout: float | None = 30,
) -> subprocess.CompletedProcess[str]:
    log.debug("exec: %s", _loggable(args))
    try:
        return subprocess.run(
            args,
            check=check,
            text=True,
            input=input_text,
            capture_output=True,
            timeout=timeout,
        )
    except FileNotFoundError as exc:
        if check:
            raise NetError(f"command not found: {args[0]}") from exc
        return subprocess.CompletedProcess(args, 127, stdout="", stderr=str(exc))
    except subprocess.CalledProcessError as exc:
        raise NetError(
            f"command failed ({exc.returncode}): {_loggable(args)}\n"
            f"stdout: {exc.stdout}\nstderr: {exc.stderr}"
        ) from exc
    except subprocess.TimeoutExpired as exc:
        # A hung command must surface as the SAME error type as a failed one.
        # `wg setconf` blocks in getaddrinfo when the Endpoint is a hostname
        # and DNS is dead - exactly the moment a travel router is rebuilding
        # tunnels. On 2026-08-02 the raw TimeoutExpired sailed past every
        # `except NetError` in ensure_tunnels, killed the whole loop pass, and
        # left a half-created pb2 that was never repaired.
        raise NetError(f"command timed out after {timeout}s: {_loggable(args)}") from exc


def dry_run() -> bool:
    return os.environ.get("ZIPPIE_DRY_RUN", "").lower() in {"1", "true", "yes"}


def run_or_dry(args: list[str], **kwargs) -> subprocess.CompletedProcess[str]:
    if dry_run():
        log.info("[dry-run] %s", _loggable(args))
        return subprocess.CompletedProcess(args, 0, stdout="", stderr="")
    return run(args, **kwargs)


@dataclass
class LinkInfo:
    ifname: str
    operstate: str
    addr_info: list[dict]
    ssid: str | None = None
    is_wireless: bool = False

    @property
    def has_v4(self) -> bool:
        return any(a.get("family") == "inet" for a in self.addr_info)

    @property
    def ipv4(self) -> str | None:
        for a in self.addr_info:
            if a.get("family") == "inet":
                return a.get("local")
        return None


_default_routes_tls = threading.local()


def _read_default_routes() -> list[dict] | None:
    """Read `ip -j route show default`, returning None if unreadable."""
    proc = run(["ip", "-j", "route", "show", "default"], check=False, timeout=5)
    if proc.returncode != 0:
        return None
    try:
        routes = json.loads(proc.stdout or "[]")
    except (ValueError, TypeError):
        return None
    return routes if isinstance(routes, list) else None


def default_routes() -> list[dict] | None:
    """Return `ip -j route show default` entries, reusing an active tick snapshot."""
    if getattr(_default_routes_tls, "active", False):
        if not getattr(_default_routes_tls, "loaded", False):
            _default_routes_tls.routes = _read_default_routes()
            _default_routes_tls.loaded = True
        return _default_routes_tls.routes
    return _read_default_routes()


_MGMT_TABLE = "16801"
_MGMT_PROTOCOL = "242"
_MGMT_RULE = [
    "priority",
    "0",
    "protocol",
    _MGMT_PROTOCOL,
    "iif",
    "lo",
    "fwmark",
    "0x80000/0xff0000",
    "lookup",
    _MGMT_TABLE,
]


def _physical_gateway(routes: list[dict], uplinks: tuple[str, ...]) -> tuple[str, str] | None:
    choices = []
    for route in routes:
        if not isinstance(route, dict):
            continue
        dev = route.get("dev")
        if (
            dev not in uplinks
            or dev == "lo"
            or dev.startswith(("pb", "br", "tun", "wg", "tap"))
            or route.get("type", "unicast") != "unicast"
            or {"linkdown", "dead"}.intersection(route.get("flags") or ())
        ):
            continue
        try:
            gw = ipaddress.IPv4Address(route["gateway"])
            metric = int(route.get("metric", 0))
        except (KeyError, ValueError, TypeError):
            continue
        if not (gw.is_multicast or gw.is_loopback or gw.is_unspecified or gw.is_reserved):
            choices.append((metric, dev, str(gw)))
    return min(choices)[1:] if choices else None


def _management_rows(command: list[str]) -> list[dict]:
    result = run(["ip", "-j", "-4", *command], timeout=5)
    try:
        rows = json.loads(result.stdout)
    except (TypeError, ValueError) as exc:
        raise NetError("cannot inspect management routing") from exc
    if not isinstance(rows, list) or not all(isinstance(r, dict) for r in rows):
        raise NetError("cannot inspect management routing")
    return [r for r in rows if str(r.get("table")) == _MGMT_TABLE]


def _management_rule_matches(row: dict) -> bool:
    # Some rule dumps omit the protocol even though the kernel accepts it
    # on add and delete. Match the full selector and reject an explicit
    # foreign protocol. Route ownership always requires the protocol tag.
    return (
        row.get("priority") == 0
        and row.get("iif") == "lo"
        and row.get("fwmark") == "0x80000"
        and row.get("fwmask") == "0xff0000"
        and str(row.get("protocol", _MGMT_PROTOCOL)) == _MGMT_PROTOCOL
    )


def _management_state() -> tuple[bool, list[dict]]:
    rules = _management_rows(["rule", "list"])
    routes = _management_rows(["route", "show", "table", "all"])
    if any(not _management_rule_matches(row) for row in rules) or any(
        str(row.get("protocol")) != _MGMT_PROTOCOL
        or row.get("dst") != "default"
        or row.get("metric") not in (1, 32767)
        for row in routes
    ):
        raise NetError("management table already in use")
    return bool(rules), routes


def _management_route(action: str, spec: list[str], metric: int) -> None:
    run_or_dry(
        [
            "ip",
            "-4",
            "route",
            action,
            *spec,
            "table",
            _MGMT_TABLE,
            "proto",
            _MGMT_PROTOCOL,
            "metric",
            str(metric),
        ],
        timeout=5,
    )


def sync_management_route(
    uplinks: tuple[str, ...], *, previous=None, force=False
) -> tuple[str, str] | None:
    """Keep marked local IPv4 control traffic off the bond.

    Reuse the tick route snapshot. A gateway change matters even when the
    bonded default did not move. Periodic forced checks repair lost rules.
    """
    if not uplinks:
        return None
    routes = default_routes()
    if routes is None:
        return previous
    gateway = _physical_gateway(routes, uplinks)
    target = gateway or ("", "")
    if not force and previous == target:
        return previous
    installed, existing = _management_state()
    # Keep a terminal route in case the kernel drops the physical route before
    # the next tick. Falling through to main would select the broken bond.
    _management_route("replace", ["unreachable", "default"], 32767)
    if gateway:
        dev, gw = gateway
        _management_route("replace", ["default", "via", gw, "dev", dev], 1)
    elif any(row["metric"] == 1 for row in existing):
        _management_route("del", ["default"], 1)
    if not installed:
        run_or_dry(["ip", "-4", "rule", "add", *_MGMT_RULE], timeout=5)
    return target


def clear_management_route() -> None:
    """Release only our own local mark rule and protocol-tagged defaults."""
    installed, routes = _management_state()
    if installed:
        run_or_dry(["ip", "-4", "rule", "del", *_MGMT_RULE], timeout=5)
    for row in routes:
        spec = ["unreachable", "default"] if row["metric"] == 32767 else ["default"]
        _management_route("del", spec, row["metric"])


def _invalidate_default_route_snapshot() -> None:
    if getattr(_default_routes_tls, "active", False):
        _default_routes_tls.loaded = False
        _default_routes_tls.routes = None


@contextlib.contextmanager
def default_route_snapshot():
    """Share a single `ip -j route show default` read across one control tick.

    Lazy and thread-local: the first default-route consumer inside the block
    reads the table once; subsequent calls to `wan_gateways()`,
    `link_gateway()`, and `foreign_default_route_exists()` on the same thread
    reuse that snapshot until the block exits or a route change invalidates it.
    """
    prev_active = getattr(_default_routes_tls, "active", False)
    prev_loaded = getattr(_default_routes_tls, "loaded", False)
    prev_routes = getattr(_default_routes_tls, "routes", None)
    _default_routes_tls.active = True
    _default_routes_tls.loaded = False
    _default_routes_tls.routes = None
    try:
        yield
    finally:
        _default_routes_tls.active = prev_active
        _default_routes_tls.loaded = prev_loaded
        _default_routes_tls.routes = prev_routes


def wan_gateways() -> dict[str, str]:
    """{ifname: gateway} for every interface with its own default route.

    THE DISCRIMINATOR BETWEEN A WAN AND A LAN. An uplink has a gateway
    somewhere else; a downstream bridge does not, because this router IS its
    gateway. Without this a "match anything with an address" rule adopts
    br-lan - the router bonding through its own LAN, which is a loop, not a
    path. On the travel router br-lan carries 10.99.0.1 and looks exactly like a candidate.

    A gateway-less `default dev X` is deliberately NOT counted: it is the same
    multi-access trap `_pin_endpoint_route` already refuses, and a link that
    cannot say where to send a packet is not an uplink.
    """
    out: dict[str, str] = {}
    routes = default_routes()
    if not routes:
        return out
    for r in routes:
        if not isinstance(r, dict):
            continue
        dev, gw = r.get("dev"), r.get("gateway")
        if dev and gw and dev not in out:
            out[dev] = gw
    return out


# (network, mask) pairs rather than a chain of octet comparisons: one branch
# instead of six, and the boundaries that actually bite are visible as prefixes
# - 172.16/12 stops at 172.31, and 100.64/10 stops at 100.127.
_PRIVATE_V4_BLOCKS = tuple(
    (base, (0xFFFFFFFF << (32 - bits)) & 0xFFFFFFFF)
    for base, bits in (
        (0x0A000000, 8),  # 10/8       RFC1918
        (0xAC100000, 12),  # 172.16/12  RFC1918
        (0xC0A80000, 16),  # 192.168/16 RFC1918
        (0x64400000, 10),  # 100.64/10  CGNAT
        (0xA9FE0000, 16),  # 169.254/16 link-local
        (0x7F000000, 8),  # 127/8      loopback
    )
)


def is_private_v4(addr: str | None) -> bool:
    """True for RFC1918 / CGNAT / link-local / loopback.

    A HOME ENDPOINT THAT RESOLVES PRIVATE IS A HIJACKED LOOKUP. On 2026-08-02
    a dead Fi dongle at 192.168.1.1 was still answering DNS, handing out a
    sequential fake address for every query including domains that do not
    exist. WireGuard resolved home to 192.168.3.95, dialled it, and sat at
    0 bytes received while every per-path metric looked ordinary. Nothing in
    the telemetry could show it; the bug was only found by reading `wg show`
    by hand. This predicate is what makes it a number.
    """
    if not addr:
        return False
    try:
        parts = [int(x) for x in addr.split(".")]
    except ValueError:
        return False
    if len(parts) != 4 or any(not 0 <= x <= 255 for x in parts):
        return False
    packed = (parts[0] << 24) | (parts[1] << 16) | (parts[2] << 8) | parts[3]
    return any((packed & mask) == base for base, mask in _PRIVATE_V4_BLOCKS)


def lan_home_endpoint(
    local_ip: str | None,
    pairings: Sequence[LanEndpoint] = (),
) -> LanEndpoint | None:
    """The LAN-side home pairing for a leg at `local_ip`, or None.

    THE HAIRPIN THIS ROUTES AROUND. At home the travel router's WAN sits on the
    house LAN while the configured endpoint is the house's OWN public address.
    The edge does not implement hairpin NAT and egresses through a VPN, so a
    leg dialling that address is answered by nothing - ICMP still replies at
    one hop, which is why naive reachability checks pass and tell you nothing
    (#204, #258).

    MATCHED ON THE LEG'S OWN ADDRESS, deliberately. This is a travel router: a
    pairing keyed on anything else would have to be turned on when it comes
    home and off when it leaves, and the trip checklist is exactly where that
    is forgotten. An address inside the network IS the evidence of being on
    that site.

    First match wins, so ordering is the operator's. A malformed pairing is
    skipped rather than raised: a typo in one entry must not take the whole
    bond down on the next reconcile, and the leg simply behaves as an ordinary
    one.
    """
    if not local_ip or not pairings:
        return None
    try:
        addr = ipaddress.ip_address(local_ip)
    except ValueError:
        return None
    for pair in pairings:
        try:
            network = ipaddress.ip_network(pair.network, strict=False)
        except ValueError:
            log.warning("lan_endpoints: %r is not a network; ignoring", pair.network)
            continue
        if addr in network:
            return pair
    return None


def wg_peer_endpoint(iface: str) -> str | None:
    """The address this tunnel is ACTUALLY dialling, not the one configured.

    Configuration says a hostname; the kernel holds whatever it resolved to.
    Those differed on 2026-08-02 and that difference was the whole outage.
    """
    if not which("wg"):
        return None
    proc = run(["wg", "show", iface, "endpoints"], check=False)
    for line in (proc.stdout or "").splitlines():
        cols = line.split()
        if len(cols) >= 2 and ":" in cols[1]:
            return cols[1].rsplit(":", 1)[0]
    return None


def pin_host_route(host_ip: str, dev: str, gw: str | None) -> bool:
    """Keep ONE address reachable off-tunnel, in the main table.

    Packet mode installs `default dev pbz0`, and the transport's remote is the
    PUBLIC home address - so without this the home endpoint resolves into the
    very tunnel it is supposed to carry. Measured on the travel router 2026-08-02 with
    packet mode live:

        ip route get 203.0.113.33              -> dev pbz0 src 10.66.0.2
        ip route get 203.0.113.33 oif apclix0  -> via 10.3.0.1 dev apclix0

    The transport's own sockets survive that because they are bound with
    SO_BINDTODEVICE and so resolve the second answer. Everything else on the
    box gets the first, and `_ensure_packet_tunnel` asserted in its docstring
    that this could not happen ("the endpoint is LOOPBACK") - true of pbz0's
    PEER, false of the transport's remote.

    No fwmark and no private table, unlike route mode: there is one virtual
    path here, so nothing contends for the address and a plain /32 is enough.
    """
    if not host_ip or not dev:
        return False
    args = ["ip", "route", "replace", f"{host_ip}/32"]
    if gw:
        args += ["via", gw]
    args += ["dev", dev]
    proc = run(args, check=False)
    return proc.returncode == 0


def _del_route_or_absent(dest: str) -> None:
    """Delete a host route; succeed if already gone (ESRCH), raise NetError on real failures."""
    proc = run_or_dry(["ip", "route", "del", dest], check=False)
    if proc.returncode == 0:
        return
    err = (proc.stderr or "").strip()
    if "no such process" in err.lower():
        return
    raise NetError(f"ip route del {dest} failed (rc={proc.returncode}): {err}")


def unpin_host_route(host_ip: str) -> None:
    """Drop the /32. Safe when already absent; raises NetError on other failures."""
    if not host_ip:
        return
    _del_route_or_absent(f"{host_ip}/32")


_iwinfo_tls = threading.local()
_list_links_tls = threading.local()

_UNASSOCIATED_AP = "00:00:00:00:00:00"  # leak-guard-allow: unassociated AP sentinel MAC


def _read_iwinfo_info(ifname: str, timeout: float = 20) -> str | None:
    if not which("iwinfo"):
        return None
    proc = run(["iwinfo", ifname, "info"], check=False, timeout=timeout)
    if proc.returncode != 0:
        return None
    text = proc.stdout or ""
    return text if text.strip() else None


def iwinfo_info(ifname: str, timeout: float = 20) -> str | None:
    """Run `iwinfo <ifname> info`, reusing an active per-tick snapshot when present."""
    cache = getattr(_iwinfo_tls, "cache", None)
    if cache is not None:
        if ifname not in cache:
            cache[ifname] = _read_iwinfo_info(ifname, timeout=timeout)
        return cache[ifname]
    return _read_iwinfo_info(ifname, timeout=timeout)


@contextlib.contextmanager
def iwinfo_snapshot():
    """Share `iwinfo <ifname> info` output per interface across one control tick."""
    prev_cache = getattr(_iwinfo_tls, "cache", None)
    _iwinfo_tls.cache = {}
    try:
        yield
    finally:
        _iwinfo_tls.cache = prev_cache


@contextlib.contextmanager
def list_links_ssid_policy(include_ssid: bool):
    """Control whether `list_links()` probes wireless SSIDs within this scope."""
    prev = getattr(_list_links_tls, "include_ssid", None)
    _list_links_tls.include_ssid = include_ssid
    try:
        yield
    finally:
        _list_links_tls.include_ssid = prev


def parse_iwinfo_essid(text: str, access_point: str | None = None) -> str | None:
    """Parse an `iwinfo <iface> info` ESSID line using quoted-ESSID + AP cross-check semantics."""
    m = re.search(r'ESSID:\s*"(.*)"\s*$', text, re.MULTILINE)
    if not m:
        return None
    ssid = m.group(1)
    if not ssid:
        return None
    if access_point is None:
        ap_m = re.search(r"Access Point:\s*([0-9A-Fa-f:]{17})", text)
        access_point = ap_m.group(1) if ap_m else None
    if ssid == "unknown" and access_point == _UNASSOCIATED_AP:
        return None
    return ssid


def list_links(*, include_ssid: Optional[bool] = None) -> list[LinkInfo]:
    if dry_run() and not which("ip"):
        return []
    if include_ssid is None:
        scoped = getattr(_list_links_tls, "include_ssid", None)
        probe_ssid = True if scoped is None else bool(scoped)
    else:
        probe_ssid = include_ssid
    proc = run(["ip", "-j", "addr"], check=True)
    raw = json.loads(proc.stdout or "[]")
    links: list[LinkInfo] = []
    for item in raw:
        ifname = item.get("ifname") or ""
        # Skip loopback, our own tunnels (pb*/wg*), and OVERLAY interfaces that
        # ride ON the WANs rather than being one. tailscale0 in particular has a
        # real IPv4 and otherwise looks exactly like a candidate path - it
        # appeared as one on the live GL-MT3000 2026-07-27. Bonding over it
        # would be a routing loop: its own packets exit via the very WANs the
        # agent is trying to balance.
        if ifname == "lo" or ifname.startswith(("pb", "wg", "tap", "tun", "utun")):
            continue
        wireless = os.path.isdir(f"/sys/class/net/{ifname}/wireless") or os.path.exists(
            f"/sys/class/net/{ifname}/phy80211"
        )
        ssid = wifi_ssid(ifname) if (wireless and probe_ssid) else None
        links.append(
            LinkInfo(
                ifname=ifname,
                operstate=item.get("operstate", "UNKNOWN"),
                addr_info=item.get("addr_info") or [],
                ssid=ssid,
                is_wireless=wireless,
            )
        )
    return links


def _ssid_via_iwinfo(ifname: str) -> tuple[bool, str | None]:
    """OpenWrt / GL.iNet. Tried FIRST because on the GL-MT3000 none of the
    others exist at all - without this every path reports ssid=None and
    SSID-matched paths never bind (verified live 2026-07-27)."""
    text = iwinfo_info(ifname)
    if text is None:
        return (False, None)
    return (True, parse_iwinfo_essid(text))


def _ssid_via_iwgetid(ifname: str) -> tuple[bool, str | None]:
    if not which("iwgetid"):
        return (False, None)
    proc = run(["iwgetid", "-r", ifname], check=False)
    if proc.returncode != 0:
        return (False, None)
    ssid = (proc.stdout or "").strip() or None
    return (bool(ssid), ssid)


def _ssid_via_iw(ifname: str) -> tuple[bool, str | None]:
    if not which("iw"):
        return (False, None)
    proc = run(["iw", "dev", ifname, "link"], check=False)
    if proc.returncode != 0:
        return (False, None)
    m = re.search(r"SSID:\s*(.+)", proc.stdout or "")
    return (True, m.group(1).strip() if m else None)


def _ssid_via_nmcli(ifname: str) -> tuple[bool, str | None]:
    if not which("nmcli"):
        return (False, None)
    proc = run(["nmcli", "-t", "-f", "DEVICE,ACTIVE,SSID", "dev", "wifi"], check=False)
    if proc.returncode != 0:
        return (False, None)
    for line in (proc.stdout or "").splitlines():
        parts = line.split(":")
        if len(parts) >= 3 and parts[0] == ifname and parts[1] == "yes":
            return (True, parts[2] or None)
    return (True, None)


def wifi_ssid(ifname: str) -> str | None:
    """First authoritative wireless backend wins without falling through on unassociated radios."""
    for probe in (_ssid_via_iwinfo, _ssid_via_iwgetid, _ssid_via_iw, _ssid_via_nmcli):
        handled, ssid = probe(ifname)
        if handled:
            return ssid
    return None


def ensure_sysctl() -> None:
    run_or_dry(["sysctl", "-w", "net.ipv4.ip_forward=1"], check=False)
    # multipath / multipath hash policy for weighted nexthops
    run_or_dry(["sysctl", "-w", "net.ipv4.fib_multipath_hash_policy=1"], check=False)
    run_or_dry(["sysctl", "-w", "net.ipv4.fib_multipath_use_neigh=1"], check=False)


def write_wg_config(
    path: str,
    *,
    private_key: str,
    address: str,
    dns: list[str],
    peer_public_key: str,
    endpoint: str,
    allowed_ips: list[str],
    keepalive: int,
    mtu: int,
    table: str | int | None = "off",
    fwmark: int | None = None,
) -> None:
    dns_line = ", ".join(dns) if dns else ""
    table_line = f"Table = {table}\n" if table is not None else ""
    # FwMark makes the kernel stamp this tunnel's OUTER (encrypted) packets, so
    # a policy rule can steer them down one specific link. Without it every
    # tunnel follows the shared main table and they contend for one route.
    fwmark_line = f"FwMark = {hex(fwmark)}\n" if fwmark is not None else ""
    content = f"""[Interface]
PrivateKey = {private_key}
Address = {address}
MTU = {mtu}
{f"DNS = {dns_line}" if dns_line else ""}
{fwmark_line}{table_line}
[Peer]
PublicKey = {peer_public_key}
Endpoint = {endpoint}
AllowedIPs = {", ".join(allowed_ips)}
PersistentKeepalive = {keepalive}
"""
    if dry_run():
        log.info("[dry-run] write %s\n%s", path, content)
        return
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(content)
    os.chmod(path, 0o600)


def set_wg_persistent_keepalive(iface: str, peer_public_key: str, seconds: int) -> None:
    """Change one live peer's keepalive without rebuilding its interface."""
    run_or_dry(
        [
            "wg",
            "set",
            iface,
            "peer",
            peer_public_key,
            "persistent-keepalive",
            str(max(0, seconds)),
        ],
        check=True,
    )


def wg_quick_available() -> bool:
    return which("wg-quick") is not None


def _wg_up_native(conf_path: str, iface: str, address: str | None, mtu: int) -> None:
    """Bring a tunnel up with `ip` + `wg` only, no wg-quick.

    REQUIRED on OpenWrt/GL.iNet: their `wireguard-tools` package ships `wg(8)`
    and a netifd protocol helper - it does NOT include wg-quick, which is a
    bash script upstream expects you to replace with UCI `proto=wireguard`.
    Verified on the GL-MT3000 2026-07-27: `wg` present at /usr/bin/wg,
    `wg-quick` absent, so every tunnel bring-up failed with
    "command not found: wg-quick".

    wg-quick is only a convenience wrapper; this does the same four steps it
    does for our config shape (Table=off, so it installs no routes of its own -
    the agent owns routing).
    """
    # Idempotent: a leftover interface from a crashed run must not wedge us.
    run_or_dry(["ip", "link", "del", iface], check=False)
    run_or_dry(["ip", "link", "add", iface, "type", "wireguard"], check=True)

    try:
        # `wg setconf` understands ONLY the kernel-level keys. Address/MTU/DNS/
        # Table are wg-quick extensions and make it fail with "Line
        # unrecognized", so they are stripped here and applied with `ip` below
        # instead. Written 0600 next to the original because it still contains
        # the private key.
        stripped = f"{conf_path}.setconf"
        if not dry_run():
            allowed_prefixes = (
                "[interface]",
                "[peer]",
                "privatekey",
                "listenport",
                "fwmark",
                "publickey",
                "presharedkey",
                "endpoint",
                "allowedips",
                "persistentkeepalive",
            )
            kept = []
            with open(conf_path, encoding="utf-8") as fh:
                for line in fh:
                    key = line.split("=")[0].strip().lower().replace(" ", "")
                    if not line.strip() or key.startswith("#") or key in allowed_prefixes:
                        kept.append(line)
            with open(stripped, "w", encoding="utf-8") as fh:
                fh.writelines(kept)
            os.chmod(stripped, 0o600)
        run_or_dry(["wg", "setconf", iface, stripped], check=True)
        if address:
            run_or_dry(["ip", "-4", "address", "add", address, "dev", iface], check=False)
        run_or_dry(["ip", "link", "set", "mtu", str(mtu), "up", "dev", iface], check=True)
    except Exception:
        # Never leave a half-made interface behind. The link was created above,
        # so on ANY later failure it exists with no peer (or no address, or
        # still down) - and callers guard bring-up with "does the interface
        # exist", so the wreck would be mistaken for a live tunnel forever.
        # Live on the travel router 2026-08-02: `wg setconf pb2` timed out, pb2 sat DOWN,
        # and the bond stayed DEGRADED until a human restarted the agent.
        run_or_dry(["ip", "link", "del", iface], check=False)
        raise


def wg_quick_up(conf_path: str, iface: str, *, address: str | None = None, mtu: int = 1420) -> None:
    """Bring up `iface` from `conf_path`, using wg-quick when it exists."""
    if wg_quick_available():
        run_or_dry(["wg-quick", "up", conf_path], check=True)
        return
    _wg_up_native(conf_path, iface, address, mtu)


def link_is_up(iface: str) -> bool:
    """IFF_UP from sysfs, because operstate cannot answer this for WireGuard.

    A wg link that is up and working reads operstate UNKNOWN (point-to-point,
    no carrier concept), while a half-created one - link added, `wg setconf`
    failed - sits administratively DOWN. The flags word is the one signal that
    separates them, and "exists but not up" is precisely the wreck that
    ensure_tunnels must rebuild rather than trust.
    """
    try:
        with open(f"/sys/class/net/{iface}/flags", encoding="utf-8") as fh:
            return bool(int(fh.read().strip(), 16) & 1)
    except (OSError, ValueError):
        return False


def wg_quick_down(conf_path: str, iface: str | None = None) -> None:
    if wg_quick_available():
        run_or_dry(["wg-quick", "down", conf_path], check=False)
        return
    if iface:
        run_or_dry(["ip", "link", "del", iface], check=False)


def list_tunnel_interfaces(prefix: str = "pb") -> list[str]:
    """Interface names zippie owns.

    Deliberately NOT list_links(): that enumerates candidate WAN paths and
    explicitly SKIPS pb*/wg*/tailscale*, so using it to find our own tunnels
    matches nothing at all. Teardown did exactly that and silently left every
    tunnel up (observed 2026-07-27 -- `zippie down` reported success while
    pb0 and pb1 were still present).
    """
    proc = run(["ip", "-j", "link", "show"], check=False, timeout=5)
    if proc.returncode != 0 or not proc.stdout:
        return []
    try:
        raw = json.loads(proc.stdout)
    except json.JSONDecodeError:
        return []
    return [
        name
        for item in raw
        if (name := item.get("ifname") or "").startswith(prefix) and name != prefix
    ]


def del_host_route(dest: str) -> None:
    """Remove a /32 pinned route to the tunnel endpoint.

    Each tunnel installs one so its OUTER packets leave via its own link. They
    are the last zippie artifact left in the table after teardown, and a
    stale one silently pins all traffic to the home endpoint down whichever
    link happened to write it last.
    """
    _del_route_or_absent(dest)


def wg_tunnel_evidence(iface: str) -> tuple[float | None, int]:
    """(seconds since last handshake, bytes received) for `iface`.

    This is the ONLY honest answer to "is this tunnel actually carrying
    traffic". Every other signal available to the agent is measured on a layer
    underneath the tunnel and stays green while the tunnel is dead -- which is
    exactly how a bond ends up routing into a black hole.

    Read from `wg show <iface> dump`, whose peer lines are TAB-separated:

        public-key  preshared-key  endpoint  allowed-ips \\
        latest-handshake  rx-bytes  tx-bytes  persistent-keepalive

    `latest-handshake` is a unix timestamp, 0 meaning "never". Returns
    (None, 0) when the interface is absent, has no peer, or wg is unreadable --
    all of which mean "no evidence", never "healthy".
    """
    proc = run(["wg", "show", iface, "dump"], check=False, timeout=5)
    if proc.returncode != 0 or not proc.stdout:
        return (None, 0)

    newest_handshake = 0
    rx_total = 0
    # Line 0 describes the interface itself; peers start at line 1.
    for line in proc.stdout.splitlines()[1:]:
        fields = line.split("\t")
        if len(fields) < 6:
            continue
        try:
            handshake = int(fields[4])
            rx_total += int(fields[5])
        except ValueError:
            continue
        newest_handshake = max(newest_handshake, handshake)

    if newest_handshake <= 0:
        # Never completed a handshake: the peer has never answered us.
        return (None, rx_total)
    return (max(0.0, time.time() - newest_handshake), rx_total)


class TunnelActivity:
    """Is each tunnel's receive counter still ADVANCING?

    `tunnel_is_carrying()` answers two HISTORICAL questions -- did it handshake
    recently, and has it ever received bytes. A tunnel that died twenty seconds
    ago answers yes to both: its handshake is still inside the tolerance and
    its cumulative rx counter never goes down. So it stays in the bond and
    every flow hashed to it blackholes.

    Measured 2026-07-27: a bonded link was killed for 20 seconds and was NEVER
    removed from the multipath route. The single ICMP flow under test happened
    to hash to the surviving nexthop and saw 0% loss, which made the bond look
    seamless when it was not.

    PersistentKeepalive is 15s, so a live tunnel's rx counter advances at least
    that often even with no user traffic at all. Requiring FRESH movement turns
    a 180-second blind spot into roughly a 25-second one, and when ICMP is not
    filtered the ping probe still catches failures in a few seconds.

    The threshold is paired with PersistentKeepalive: it must exceed one
    keepalive interval so a single late packet cannot flap a healthy link, but
    everything above that is dead time during which flows hashed to a dead
    nexthop blackhole. Measured 2026-07-27 with keepalive=15 / threshold=25: a
    22s link kill never evicted the dead tunnel and ~11% of multi-flow traffic
    was lost for the whole window.

    With keepalive=3 a healthy tunnel proves itself every 3s, so 7s tolerates
    two missed keepalives and still evicts a dead link inside ~7s. This is the
    binding constraint on failover speed: it can only drop as far as the
    keepalive interval allows.
    """

    def __init__(self, stale_after_s: float = 7.0, _clock=time.monotonic) -> None:
        self.stale_after_s = stale_after_s
        self._clock = _clock
        # iface -> (last rx value, when it last CHANGED)
        self._seen: dict[str, tuple[int, float]] = {}

    def observe(self, iface: str, rx_bytes: int) -> None:
        now = self._clock()
        previous = self._seen.get(iface)
        if previous is None or rx_bytes != previous[0]:
            self._seen[iface] = (rx_bytes, now)

    def is_advancing(self, iface: str) -> bool:
        """False once the counter has been frozen longer than the tolerance.

        Unknown interfaces return True: a tunnel observed for the first time
        has not had a chance to move yet, and reporting it dead would tear down
        every tunnel on the first reconcile after a restart.
        """
        previous = self._seen.get(iface)
        if previous is None:
            return True
        return (self._clock() - previous[1]) <= self.stale_after_s

    def forget(self, iface: str) -> None:
        self._seen.pop(iface, None)


def tunnel_is_carrying(iface: str, *, handshake_max_age_s: float = 180.0) -> bool:
    """Whether `iface` has demonstrably moved bytes recently.

    Requires BOTH a recent handshake and a non-zero receive counter. Either one
    alone is insufficient: a handshake proves the peer was reachable at some
    point but not that data flows, and rx-bytes alone can be stale from a
    session that has since died.
    """
    age, rx = wg_tunnel_evidence(iface)
    if age is None or rx <= 0:
        return False
    return age <= handshake_max_age_s


# NOTE (2026-07-27): lan_is_failed_closed() and clear_lan_fail_closed() lived
# here. They deleted ip rules at priorities 800/9910/9920 on the belief that the
# router's VPN machinery armed them when a WireGuard interface appeared and
# orphaned them afterwards.
#
# That was WRONG and the code was destructive. All three rules are present on a
# CLEAN BOOT of the GL-MT3000 with zippie never started, and the LAN pings out
# at 7.7 ms alongside them -- real forwarded packets carry an fwmark that
# earlier rules (6000/9000) match, so they never reach the 9920 blackhole. They
# are ordinary vendor configuration.
#
# The detector could not tell healthy from broken either: it matched any rule
# containing "blackhole" plus "iif" or "fwmark", which a healthy router always
# has. So every teardown deleted working vendor routing, and the watchdog --
# whose own LAN probe false-negatived the same way -- invoked teardown every
# three minutes. That took the router off the network and needed a physical
# power cycle. Do not reintroduce either function: teardown must only ever undo
# what this agent installed.


# Priority for zippie's per-link rules. Above the router's own VPN policy
# rules (1099+) would fight them; below 800 collides with its fail-closed
# lookups. 300 sits in the gap: after `local`, before anything vendor-owned.
ZIPPIE_RULE_PRIORITY = 300


def ip_rule_ensure(fwmark: int, table: int, priority: int = ZIPPIE_RULE_PRIORITY) -> None:
    """Point one fwmark at one routing table, idempotently.

    `ip rule add` is additive, not idempotent -- calling it every reconcile
    stacks duplicate rules until the table is unreadable. Delete first.
    """
    run_or_dry(["ip", "rule", "del", "fwmark", hex(fwmark)], check=False)
    run_or_dry(
        [
            "ip",
            "rule",
            "add",
            "fwmark",
            hex(fwmark),
            "table",
            str(table),
            "priority",
            str(priority),
        ],
        check=False,
    )


def link_gateway(iface: str) -> str | None:
    """The next hop reachable ON `iface`, or None.

    Never returns a gateway belonging to a DIFFERENT interface. The previous
    implementation fell back to "any default route's gateway", which on
    2026-07-27 handed the WiFi gateway (192.0.2.1) to the LTE dongle. The
    kernel rejects `default via 192.0.2.1 dev eth2`, so the dongle's private
    table stayed EMPTY and its tunnel went dead with no error logged anywhere.

    Falls back through progressively weaker evidence, all of it scoped to the
    interface itself, because the main table's default route is not guaranteed
    to exist -- netifd withdraws it while another route owns the destination.
    """
    # 1. A default route via this interface.
    for route in default_routes() or ():
        if isinstance(route, dict) and route.get("dev") == iface and route.get("gateway"):
            return route["gateway"]

    # 2. Any route on this interface that names a gateway.
    proc = run(["ip", "-j", "route", "show", "dev", iface], check=False, timeout=5)
    try:
        routes = json.loads(proc.stdout or "[]")
    except json.JSONDecodeError:
        routes = []
    for route in routes:
        if route.get("gateway"):
            return route["gateway"]

    # 3. Point-to-point WAN: on a /30 or /31 the peer is the only other host,
    #    which is what an LTE dongle hands out.
    proc = run(["ip", "-j", "-4", "addr", "show", "dev", iface], check=False, timeout=5)
    try:
        for item in json.loads(proc.stdout or "[]"):
            for addr in item.get("addr_info", []):
                local, prefix = addr.get("local"), addr.get("prefixlen")
                if not local or prefix not in (30, 31):
                    continue
                octets = local.split(".")
                if len(octets) != 4:
                    continue
                last = int(octets[3])
                base = last - (last % 4) if prefix == 30 else last - (last % 2)
                peer = base + 1 if prefix == 30 else (last ^ 1)
                if peer != last:
                    return ".".join(octets[:3] + [str(peer)])
    except (json.JSONDecodeError, ValueError):
        pass
    return None


def link_is_pointopoint(dev: str) -> bool:
    """IFF_POINTOPOINT (0x10) from sysfs; False for missing interfaces."""
    try:
        flags = int(open(f"/sys/class/net/{dev}/flags").read().strip(), 16)
    except (OSError, ValueError):
        return False
    return bool(flags & 0x10)


def pin_link_table(table: int, dev: str, gw: str | None) -> bool:
    """Give one physical link a private table holding only its default route.

    THIS is what lets several tunnels reach the SAME home endpoint over
    DIFFERENT links. Previously each tunnel wrote `<endpoint>/32 via <its gw>`
    into the MAIN table with `ip route replace`, so the last tunnel to start
    silently overwrote every earlier one and ALL tunnels' outer packets left
    via one link. The others could never complete a handshake -- observed live
    2026-07-27: pb0 sat at handshake=NEVER because pb1 had taken the route.

    Each tunnel now marks its own encrypted packets (WireGuard's FwMark) and
    those packets are steered here, so the links no longer contend.
    """
    if not gw and link_is_pointopoint(dev):
        # A point-to-point link (WireGuard, tun) has no gateway BY DESIGN -
        # `default dev X` is the correct, unambiguous route. This is what lets
        # a VPN interface (e.g. a Proton WG tunnel on the router itself) serve
        # as a bonded UPLINK: zippie-over-proton0-over-eth0, the
        # self-contained "outside the house from anywhere" architecture
        # (#2106 follow-up, 2026-07-30).
        args = ["ip", "route", "replace", "default", "dev", dev, "table", str(table)]
        proc = run_or_dry(args, check=False)
        if proc.returncode != 0:
            log.error(
                "could not pin p2p %s into table %s: %s",
                dev,
                table,
                (proc.stderr or "").strip() or "unknown error",
            )
            return False
        return True
    if not gw:
        # A gateway-less `default dev X` on a multi-access link is a TRAP: the
        # kernel accepts it and then ARPs for every destination, so the pin
        # "succeeds", the tunnel limps at near-zero throughput, probes read
        # degraded-but-carrying, and the heal ladder (which triggers on pin
        # FAILURE) never fires. Measured live 2026-07-30: t100 held
        # `default dev eth0 scope link` while pb0 moved 75 KB against a
        # sibling's 911 KB, masking a dead route for the whole gauntlet round.
        # Point-to-point links get their gateway derived in link_gateway();
        # everything else must fail loudly here so recovery can start.
        log.error(
            "refusing gateway-less pin of %s into table %s -- multi-access link "
            "with no usable gateway; the tunnel cannot route until one exists",
            dev,
            table,
        )
        return False
    args = ["ip", "route", "replace", "default", "via", gw, "dev", dev, "table", str(table)]
    proc = run_or_dry(args, check=False)
    if proc.returncode != 0:
        # Swallowing this is what made the 2026-07-27 failure undiagnosable: an
        # empty private table means that tunnel's marked packets have nowhere to
        # go, so it goes dead -- and every other surface still looked healthy.
        log.error(
            "could not pin %s into table %s (gw=%s): %s -- this tunnel cannot route",
            dev,
            table,
            gw or "none",
            (proc.stderr or "").strip() or "unknown error",
        )
        return False
    return True


def clear_link_tables(fwmarks: list[int], tables: list[int]) -> None:
    """Remove the per-link rules and tables. Only ever deletes."""
    for mark in fwmarks:
        run_or_dry(["ip", "rule", "del", "fwmark", hex(mark)], check=False)
    for table in tables:
        run_or_dry(["ip", "route", "flush", "table", str(table)], check=False)


# Dedicated chains so teardown is exact: flush and delete what is ours, never
# guess which rules in a shared chain we added.
_FW_CHAIN = "ZIPPIE"
_FW_SPECS = (
    # (table, parent chain)
    ("nat", "POSTROUTING"),
    ("filter", "FORWARD"),
    ("mangle", "FORWARD"),
)


def _iptables(table: str, *args: str, check: bool = False):
    return run_or_dry(["iptables", "-t", table, *args], check=check)


def _refuses_into(rule: str, ifaces: list[str]) -> bool:
    """Does this `iptables -S` rule drop or reject traffic leaving by one of `ifaces`?"""
    words = rule.split()
    out = any(
        word == "-o" and words[i - 1] != "!" and words[i + 1] in ifaces
        for i, word in enumerate(words[:-1])
    )
    refuses = any(
        word == "-j" and words[i + 1] in ("DROP", "REJECT") for i, word in enumerate(words[:-1])
    )
    return out and refuses


def _forward_layout(parent: str, ifaces: list[str]) -> tuple[int, int]:
    """(last refusal into a tunnel, first jump to our chain), 1-based, 0 for none.

    Only rules above the system firewall's own section count. OpenWrt marks that
    section with a `!fw3` comment and ends it with a catch-all reject, so a jump
    placed inside or below it would leave every client without the bond.
    """
    proc = _iptables("filter", "-S", parent)
    if proc.returncode != 0:
        log.warning("firewall: cannot read %s, its refusals are not looked at", parent)
        return 0, 0
    refusal = jump = 0
    rules = [ln for ln in (proc.stdout or "").splitlines() if ln.startswith("-A ")]
    for number, rule in enumerate(rules, 1):
        if "!fw3" in rule:
            break
        if _refuses_into(rule, ifaces):
            refusal = number
        elif not jump and rule == f"-A {parent} -j {_FW_CHAIN}":
            jump = number
    return refusal, jump


def _place_jump(table: str, parent: str, ifaces: list[str]) -> None:
    """Have exactly one jump to our chain, at the top but below any refusal.

    Our filter chain ACCEPTS what leaves by a tunnel, and the first match
    decides. A rule that refuses some of that traffic therefore works only above
    our jump, so the jump goes below it on every start.
    """
    refusal, jump = _forward_layout(parent, ifaces) if table == "filter" else (0, 0)
    present = _iptables(table, "-C", parent, "-j", _FW_CHAIN).returncode == 0
    above_a_refusal = 0 < jump < refusal
    if present and not above_a_refusal:
        return
    _iptables(table, "-I", parent, str(refusal + 1), "-j", _FW_CHAIN)
    if present:
        # -D takes the first match, the old one above. Insert first, so that
        # clients are never without the jump.
        _iptables(table, "-D", parent, "-j", _FW_CHAIN)
        log.info("firewall: moved our %s jump below a rule that refuses a tunnel", parent)


# The iface set ensure_firewall last applied. On this hardware the declarative
# rebuild costs ~20 forked iptables execs (~1.8s measured live 2026-07-30), so
# an unchanged set must be a no-op: the rebuild cost was the dominant term in
# failover latency and in the control-loop period itself.
_fw_applied: set | None = None

_SPLIT_TABLE = "zippie_split"
_split_warned = False


def _split_large_udp(limit: int, tunnels: Sequence[str]) -> None:
    """Let the router split UDP packets the tunnel cannot carry whole.

    A VPN app behind the router sends packets of about 1340 bytes marked "do not
    fragment", and may ignore the ICMP message that they are too large. TCP has its
    MSS clamp; this is the same for UDP. The mark has to go before routing, where the
    kernel drops the packet, and iptables cannot change it. HTTP/3 keeps its mark: it
    finds its own size, and a split packet is lost when either half is. What comes out
    of a tunnel has fitted it, so it is left alone.
    """
    global _split_warned
    inward = ", ".join(f'"{name}"' for name in tunnels)
    rules = f"""table ip {_SPLIT_TABLE}
delete table ip {_SPLIT_TABLE}
table ip {_SPLIT_TABLE} {{
  chain pre {{
    type filter hook prerouting priority -150; policy accept;
    iifname != {{ {inward} }} ip protocol udp ip length > {limit} udp dport != 443 ip frag-off & 0x4000 != 0 ip frag-off set 0
  }}
}}
"""
    done = run_or_dry(["nft", "-f", "-"], check=False, input_text=rules)
    if done.returncode != 0 and not _split_warned:
        _split_warned = True
        reason = (done.stderr or "").strip()
        log.warning("firewall: large UDP packets that forbid splitting stay lost: %s", reason)


def _firewall_rules(ifaces: list[str], first: Sequence[str]) -> list[tuple[str, list[str]]]:
    """Every rule of our chains as (table, rule), in order."""
    rules: list[tuple[str, list[str]]] = []
    for iface in ifaces:
        # Source-NAT client traffic onto the tunnel address.
        rules.append(("nat", ["-o", iface, "-j", "MASQUERADE"]))
        # Permit LAN -> tunnel, and the replies back.
        rules.append(("filter", ["-o", iface, "-j", "ACCEPT"]))
        replies = ["-m", "conntrack", "--ctstate", "RELATED,ESTABLISHED"]
        rules.append(("filter", ["-i", iface, *replies, "-j", "ACCEPT"]))
        # Clamp MSS both ways so large TCP does not silently blackhole.
        syn = ["-p", "tcp", "--tcp-flags", "SYN,RST", "SYN"]
        for direction in ("-o", "-i"):
            clamp = ["-j", "TCPMSS", "--clamp-mss-to-pmtu"]
            rules.append(("mangle", [direction, iface, *syn, *clamp]))
        tos = ["-j", "TOS", "--set-tos"]
        others = ["-m", "tos", "--tos", "0x01/0x03", *tos, "0x00/0x03"]
        rules.append(("mangle", ["-o", iface, *others]))
        for mac in first:
            ours = ["-m", "mac", "--mac-source", mac, *tos, "0x01/0x03"]
            rules.append(("mangle", ["-o", iface, *ours]))
    return rules


def _firewall_is_whole(rules: list[tuple[str, list[str]]]) -> bool:
    """Whether the kernel has exactly these rules, and the jumps to them."""
    for table, parent in _FW_SPECS:
        listed = _iptables(table, "-S", _FW_CHAIN)
        there = [ln for ln in (listed.stdout or "").splitlines() if ln.startswith("-A ")]
        wanted = [rule for of, rule in rules if of == table]
        if listed.returncode != 0 or len(there) != len(wanted):
            return False
        if _iptables(table, "-C", parent, "-j", _FW_CHAIN).returncode != 0:
            return False
        if any(_iptables(table, "-C", _FW_CHAIN, *rule).returncode != 0 for rule in wanted):
            return False
    return True


def ensure_firewall(
    ifaces: list[str],
    *,
    force: bool = False,
    first: Sequence[str] = (),
    split_over: int | None = None,
    adopt: bool = False,
) -> None:
    """Let LAN clients actually USE the tunnels.

    pb* interfaces belong to no firewall zone. With the router's FORWARD policy
    set to DROP and MASQUERADE bound to the physical WANs only, a perfectly
    healthy tunnel carries nothing: forwarded client packets are dropped, and
    any that got through would leave with an unroutable tunnel-private source.

    Observed live 2026-07-27 -- pb1 completed a handshake and received 37 KB
    while every LAN client saw 100% packet loss, and the router's own DNS
    (routed into the tunnel) failed with `doh resolve: context deadline
    exceeded`. The bond was up and carrying nothing.

    MSS clamping is included deliberately: at a 1420-byte tunnel MTU, TCP that
    negotiates a LAN-sized MSS blackholes on large packets while ping and DNS
    keep working -- the "internet is broken but only for some sites" failure.

    Skips the rebuild entirely when the iface set is unchanged (see
    _fw_applied above). `force=True` rebuilds regardless -- the agent uses it
    periodically as self-heal in case something else flushed the chains.

    `first` names the MAC addresses whose packets go first inside the bond. WireGuard
    copies only the two ECN bits to the outside, so ECT(1) is the mark the engine can
    read. It is taken off everybody else's packets first.

    `split_over` is the size above which a UDP packet is split (_split_large_udp).

    `adopt` is for an agent that took a running bond over (#806): clients use these
    rules now, so a whole set stays, also under `force`, and counts as no change.
    """
    global _fw_applied
    wanted = {*ifaces, *first, split_over}
    if not force and _fw_applied == wanted:
        return
    rules = _firewall_rules(ifaces, first)
    if adopt and _firewall_is_whole(rules):
        for table, parent in _FW_SPECS:
            _place_jump(table, parent, ifaces)  # a refusal may be new; no gap in this
        if split_over is not None:
            _split_large_udp(split_over, ifaces)  # one transaction, never half there
        _fw_applied = wanted
        log.info("firewall: found whole, left as it is")
        return
    for table, parent in _FW_SPECS:
        # Create the chain if absent, then flush so this call is declarative.
        _iptables(table, "-N", _FW_CHAIN)
        _iptables(table, "-F", _FW_CHAIN)
        _place_jump(table, parent, ifaces)
    for table, rule in rules:
        _iptables(table, "-A", _FW_CHAIN, *rule)
    if split_over is not None:
        _split_large_udp(split_over, ifaces)
    # LOG THE CHANGE, NOT THE REBUILD (#87). The agent calls this with
    # force=True periodically as self-heal, so the rebuild happens whether or
    # not anything moved - and announcing each one put a line in the router's
    # small in-RAM log every ~40 s. Measured on the travel router after the packet-mode pair
    # was silenced: four of the five remaining lines were this one.
    #
    # Which tunnels are masqueraded IS worth a line when it changes; that the
    # same set was reapplied is the mechanism working.
    changed = _fw_applied != wanted
    _fw_applied = wanted
    if ifaces and changed:
        log.info("firewall: tunnels %s masqueraded, forwarded and MSS-clamped", ", ".join(ifaces))
        # Only a CHANGED set: the periodic forced rebuild is self-heal, not a
        # reload the resolver client's connections can notice.
        note_reload("firewall tunnels changed")
    elif ifaces:
        log.debug("firewall: rebuilt unchanged (%s)", ", ".join(ifaces))


def clear_firewall() -> None:
    """Remove every rule this module added. Only ever deletes."""
    global _fw_applied
    _fw_applied = None
    run_or_dry(["nft", "delete", "table", "ip", _SPLIT_TABLE], check=False)
    for table, parent in _FW_SPECS:
        # Bounded. A `while rc == 0` loop here never terminates if the delete
        # keeps reporting success, which hangs teardown with the firewall half
        # dismantled. Duplicate jumps are a bug worth clearing, but there is no
        # legitimate reason for more than a handful.
        for _ in range(8):
            if _iptables(table, "-D", parent, "-j", _FW_CHAIN).returncode != 0:
                break
        else:
            log.warning("firewall: %s/%s jump still present after 8 deletes", table, parent)
        _iptables(table, "-F", _FW_CHAIN)
        _iptables(table, "-X", _FW_CHAIN)


# Zippie's default route ALWAYS carries this metric, and nothing else uses it.
#
# This is what makes the agent unable to strand the device it runs on. The
# routes netifd/NetworkManager install for each physical WAN (metric 20, 30,
# ...) stay in the table UNDERNEATH ours, so:
#
#   - while a tunnel is healthy, metric 1 wins and everything rides the bond;
#   - the moment our route is withdrawn -- deliberately, on crash, or on
#     `zippie down` -- the kernel falls straight back to the physical WAN
#     with no action required from us.
#
# The previous code installed with NO metric (implicitly 0) and tore down with
# a bare `ip route del default`. Both are unsafe: a metric-0 route outranks the
# real ones AND survives the agent (it pinned all traffic to a metered 4G
# dongle for hours on 2026-07-27), while a bare delete removes whichever
# default happens to be best -- including netifd's, which strands the box with
# no way back in. Observed live: the router became unreachable and needed a
# physical power-cycle (infra#2065).
ZIPPIE_ROUTE_METRIC = 1


def foreign_default_route_exists(
    iface_prefix: str = "pb",
    *,
    exclude_interfaces: frozenset[str] = frozenset(),
) -> bool:
    """Is there a default route that is NOT ours, AND not one of our own legs'
    physical interfaces, to fall back to?

    `exclude_interfaces` is #70's fix: the travel router's 2026-09-11 incident
    had `apclix0` carrying BOTH the tunnelled hotspot leg AND netifd's own
    untunnelled default at metric 20. `foreign_default_route_exists` counted
    that as a fallback because its device did not start with `iface_prefix` -
    correct by the old question, wrong by the one that matters: standing aside
    for a route that rides the SAME radio as one of the bond's own legs does
    not reach a different path, it just drops every other leg and keeps the
    bond's worst one, unbonded. Passing the bond's own matched interfaces here
    makes such a route count the same as no fallback at all - the caller
    (BondAgent._install_default_route) holds instead of standing down, exactly
    as it already does for a true sole uplink (#202).

    Deliberately every MATCHED leg, not only ones currently carrying: a leg
    held at weight 0 or momentarily shed is still the same physical radio, and
    the incident this exists for is about that radio, not this pass's weight.

    THE QUESTION EVERY REMEDY IN THIS SYSTEM HAS TO ASK. Withdrawing zippie's
    metric-1 route only helps if netifd's per-WAN default is sitting underneath
    it. When a phone relay is the only uplink there is nothing underneath - the
    relay is reached over the LAN, so netifd has no default via it - and
    standing aside removes the household's last path.

    Measured 2026-08-17: 27 standdowns in one boot, every ~5 minutes, because
    the phone leg ran 730-850ms against a 500ms floor. Ethernet was plugged in,
    so each fell back harmlessly. On the phone alone every one would have been a
    ~45-second total outage (#202). The watchdog learned the same lesson in
    #188, and carrying.sh asks the same question in shell.

    Ours is identified by the INTERFACE PREFIX, not by metric: a metric can be
    reconfigured, and GL's multi-WAN daemon writes routes this agent does not
    own.

    UNKNOWN IS NOT ABSENT. If the table cannot be read this returns True, so the
    caller does NOT stand down. A needless hold costs a slow path; a wrong
    withdrawal costs every path.
    """
    routes = default_routes()
    # EMPTY OUTPUT IS AMBIGUOUS, and getting this backwards is dangerous in the
    # quiet direction. A clean run with no routes genuinely means "nothing to
    # fall back to". A run that never happened - `ip` missing (returncode 127,
    # which is every developer machine) or the command failing - returns None
    # from default_routes(), and reading THAT as "no fallback" would suppress
    # every standdown on a box where the check is simply broken.
    if routes is None:
        return True
    for r in routes:
        dev = (r or {}).get("dev") or ""
        if dev.startswith(iface_prefix) or dev in exclude_interfaces:
            continue
        return True
    return False


def ip_route_replace_multipath(nexthops: list[tuple[str, int]]) -> None:
    """Install (or withdraw) ONLY zippie's own default route.

    nexthops: list of (dev, weight). An empty list withdraws our route and
    leaves every other default in place.
    """
    if not nexthops:
        # Scoped to OUR metric: never touches netifd's routes.
        run_or_dry(
            ["ip", "route", "del", "default", "metric", str(ZIPPIE_ROUTE_METRIC)],
            check=False,
        )
        _invalidate_default_route_snapshot()
        return
    args: list[str] = ["ip", "route", "replace", "default", "metric", str(ZIPPIE_ROUTE_METRIC)]
    if len(nexthops) == 1:
        dev, _w = nexthops[0]
        args.extend(["dev", dev])
    else:
        for dev, weight in nexthops:
            args.extend(["nexthop", "dev", dev, "weight", str(max(1, weight))])
    run_or_dry(args, check=True)
    _invalidate_default_route_snapshot()


# How long a resolver restart may take before it is abandoned. procd answers in
# well under a second on the GL-MT3000; the ceiling exists because the kick runs
# inline on the control loop, under the agent's lock, so a hung init script has
# to cost one pass rather than the whole agent.
RESOLVER_KICK_TIMEOUT_S = 5.0


class ResolverKicker:
    """Make the router's OWN resolver re-dial after the default route moves.

    THE 2026-08-02 OUTAGE. The instant `default dev pbz0` was installed on the travel router
    the router lost DNS outright - `curl` exit 6 on the box - while
    `nslookup <name> 1.1.1.1` THROUGH the tunnel answered normally. Forwarding,
    NAT and the tunnel were healthy the entire time, so nothing in the datapath
    was wrong: nextdns's established DoH upstream connections were still bound
    to the OLD egress source address, and after the flip they black-hole with
    no prompt re-dial. /etc/resolv.conf points at 127.0.0.1, so that is no DNS
    for the router AND for every LAN client behind it.

    `/etc/init.d/nextdns restart` fixed it instantly and is the ONLY action
    proven against this failure, which is why this restarts rather than
    reloading or signalling - neither of those was tried on the live box.

    RESTARTING A RESOLVER IS ITSELF A SMALL OUTAGE, so the kick fires only when
    the default route ACTUALLY moved (see BondAgent._install_default_route) and
    at most once per `min_interval_s`. The control loop runs about twice a
    second; an unrate-limited kick on a flapping bond would be a permanent LAN
    DNS outage, which is strictly worse than the bug it fixes.

    An absent init script is ordinary - a dev box, or a router that resolves
    some other way - and is announced once, then ignored forever. An empty
    `service` disables the mechanism outright.
    """

    def __init__(
        self,
        service: str,
        *,
        min_interval_s: float = 10.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.service = (service or "").strip()
        # A negative interval is clamped rather than rejected: a knob reached
        # for on a router in a car, over a phone hotspot, must never be able to
        # stop the agent from starting (same rule as bufferbloat_shed_ratio).
        self.min_interval_s = max(0.0, float(min_interval_s))
        self._clock = clock
        self._last_kick: float | None = None
        self._announced_absent = False
        # Cumulative, surfaced in status.json. From off the device this is the
        # only evidence that the mechanism is load-bearing at all - or that a
        # bond is flapping hard enough to be restarting DNS repeatedly.
        self.kicks = 0
        self.suppressed = 0

    @property
    def enabled(self) -> bool:
        return bool(self.service)

    def _present(self) -> bool:
        """Is there an init script here to run?

        Dry-run answers YES without touching the filesystem: the point of a dry
        run is to show what WOULD happen on the router, and the developer
        laptop it runs on has no /etc/init.d/nextdns. run_or_dry below is what
        keeps it from actually executing.
        """
        if dry_run():
            return True
        return os.access(self.service, os.X_OK)

    def kick(self, reason: str) -> bool:
        """Restart the resolver. True only when the restart actually ran."""
        if not self.enabled:
            return False
        if not self._present():
            if not self._announced_absent:
                self._announced_absent = True
                log.info(
                    "resolver kick disabled: %s is not an executable init script "
                    "here - router DNS has to survive route flips on its own",
                    self.service,
                )
            return False
        now = self._clock()
        if self._last_kick is not None and now - self._last_kick < self.min_interval_s:
            self.suppressed += 1
            log.debug("resolver kick suppressed (%.1fs cooldown): %s", self.min_interval_s, reason)
            return False
        # Armed BEFORE the attempt, deliberately: a resolver that refuses to
        # restart must not be asked again on the next pass, twice a second.
        self._last_kick = now
        log.warning("restarting %s: %s", self.service, reason)
        try:
            proc = run_or_dry(
                [self.service, "restart"], check=False, timeout=RESOLVER_KICK_TIMEOUT_S
            )
        except NetError as exc:
            # A route flip must never fail because DNS would not restart.
            log.error("resolver kick failed: %s", exc)
            return False
        if proc.returncode != 0:
            log.error(
                "resolver kick: %s restart exited %s: %s",
                self.service,
                proc.returncode,
                (proc.stderr or "").strip() or "no output",
            )
            return False
        self.kicks += 1
        return True


def ping_rtt_ms(
    host: str,
    *,
    interface: str | None = None,
    count: int = 3,
    timeout_s: int = 2,
    size: int | None = None,
) -> tuple[float | None, float]:
    """Return (avg_rtt_ms, loss_pct) using system ping if available.

    `size` is the ICMP payload in bytes (ping -s). The packet-mode route gate
    needs proof that BULK-sized frames round-trip, not just probes: on
    2026-08-02 a bond passed every 17-byte keepalive for hours while every
    full-size data frame died, and nothing small can catch that failure class.
    """
    if not which("ping"):
        return None, 100.0
    args = ["ping", "-n", "-c", str(count), "-W", str(timeout_s)]
    if interface:
        # Linux ping -I iface
        args.extend(["-I", interface])
    if size is not None:
        args.extend(["-s", str(size)])
    args.append(host)
    proc = run(args, check=False, timeout=timeout_s * count + 2)
    out = (proc.stdout or "") + (proc.stderr or "")
    loss = 100.0
    m_loss = re.search(r"(\d+(?:\.\d+)?)% packet loss", out)
    if m_loss:
        loss = float(m_loss.group(1))
    m_rtt = re.search(r"rtt [^=]+=\s*[\d.]+/([\d.]+)/", out)
    if not m_rtt:
        m_rtt = re.search(r"round-trip [^=]+=\s*[\d.]+/([\d.]+)/", out)
    rtt = float(m_rtt.group(1)) if m_rtt else None
    return rtt, loss


DNS_RESOLVE_TIMEOUT_S = 2.0
_MAX_INFLIGHT_RESOLVERS = 2
_RESOLVE_LOCK = threading.Lock()


class _InflightResolve:
    __slots__ = ("done", "addr", "exc")

    def __init__(self) -> None:
        self.done = threading.Event()
        self.addr: str | None = None
        self.exc: BaseException | None = None


_INFLIGHT_RESOLVERS: dict[str, _InflightResolve] = {}


def _run_resolve_worker(host: str, state: _InflightResolve) -> None:
    import socket

    try:
        state.addr = socket.gethostbyname(host)
    except BaseException as exc:  # noqa: BLE001 - re-raised on the caller thread
        state.exc = exc
    finally:
        with _RESOLVE_LOCK:
            if _INFLIGHT_RESOLVERS.get(host) is state:
                del _INFLIGHT_RESOLVERS[host]
        state.done.set()


def _acquire_resolve_slot(host: str) -> tuple[_InflightResolve, bool]:
    with _RESOLVE_LOCK:
        existing = _INFLIGHT_RESOLVERS.get(host)
        if existing is not None:
            return existing, False
        if len(_INFLIGHT_RESOLVERS) >= _MAX_INFLIGHT_RESOLVERS:
            raise NetError(
                f"cannot resolve {host}: {_MAX_INFLIGHT_RESOLVERS} resolver threads already in flight"
            )
        state = _InflightResolve()
        _INFLIGHT_RESOLVERS[host] = state
        return state, True


def resolve_host(host: str, *, timeout: float = DNS_RESOLVE_TIMEOUT_S) -> str:
    """If host is already an IP, return it; else resolve A record.

    BOUNDED ON PURPOSE. `socket.gethostbyname` takes no timeout argument and is
    not governed by `socket.setdefaulttimeout`, so it blocks for however long
    the system resolver decides - which on a travel device attached to a
    captive-portal or half-dead wifi can be tens of seconds. That is the exact
    condition this agent exists to route around, so it must never be the thing
    that wedges the loop. Resolve on a bounded pool of daemon worker threads,
    deduplicating concurrent lookups for the same host and giving up at
    `timeout`.
    """
    import socket

    try:
        socket.inet_aton(host)
        return host
    except OSError:
        pass

    # Plain daemon threads, deliberately NOT ThreadPoolExecutor: the executor's
    # context manager calls shutdown(wait=True) on exit, which would block on the
    # very hang this timeout exists to escape, and its worker threads are not
    # daemons so a stuck resolver can also delay interpreter exit. A bounded map
    # of daemon threads gives up cleanly and prevents unbounded thread leaks.
    state, is_owner = _acquire_resolve_slot(host)
    if is_owner:
        worker = threading.Thread(
            target=_run_resolve_worker,
            args=(host, state),
            name="pb-resolve",
            daemon=True,
        )
        try:
            worker.start()
        except BaseException:
            with _RESOLVE_LOCK:
                if _INFLIGHT_RESOLVERS.get(host) is state:
                    del _INFLIGHT_RESOLVERS[host]
            state.done.set()
            raise

    if not state.done.wait(timeout):
        # Thread is abandoned until it exits on its own - Python cannot
        # interrupt a blocking resolver. Its finally block releases the slot
        # when it eventually returns, and as a daemon it dies with the process.
        raise NetError(f"cannot resolve {host}: timed out after {timeout}s")
    if state.exc is not None:
        if isinstance(state.exc, OSError):
            raise NetError(f"cannot resolve {host}: {state.exc}") from state.exc
        raise state.exc
    if state.addr is None:
        raise NetError(f"cannot resolve {host}: empty resolver result")
    return state.addr


# `ip -4 monitor address` deletion lines look like:
#   Deleted 5: apclix0    inet 172.20.10.2/28 brd 172.20.10.15 scope global apclix0
# Continuation lines (valid_lft ...) and additions (no "Deleted") must not match.
_ADDR_DELETED_RE = re.compile(r"^Deleted\s+\d+:\s+(\S+?):?\s+inet\s")

# `ip -4 monitor route` default-route deletion lines look like (captured live
# on the GL-MT3000, 2026-07-30):
#   Deleted default via 10.4.0.1 dev eth0 proto static metric 10
# Non-default deletions ("Deleted 10.99.99.0/30 via ...") must not match.
_ROUTE_DEFAULT_DELETED_RE = re.compile(r"^Deleted\s+default\s.*\bdev\s+(\S+)")


def parse_addr_deleted(line: str) -> str | None:
    """Interface name from an `ip -4 monitor address` deletion line, else None."""
    m = _ADDR_DELETED_RE.match(line)
    return m.group(1) if m else None


def parse_default_route_deleted(line: str) -> str | None:
    """Interface whose DEFAULT route was just deleted, else None.

    netifd withdraws an uplink's default on DHCP transitions while the
    address stays valid (upstream renumber/restart) - the tunnel riding it
    black-holes with no address event at all. Observed three times live on
    2026-07-30; recovery needed a manual `ifup wan` every time (#2106).
    """
    m = _ROUTE_DEFAULT_DELETED_RE.match(line)
    return m.group(1) if m else None


class AddressLossMonitor:
    """Fire a callback the instant the kernel deletes an IPv4 address.

    RTM_DELADDR is the kernel's own, immediate word that a link is gone --
    netifd deletes the address the moment WiFi drops or a dongle unplugs.
    Every probe-based mechanism in this agent needs seconds to INFER the same
    fact, and during that window the bonded metric-1 route outranks a healthy
    physical WAN. Probes remain the right tool for a link that is up but sick;
    this is for a link that is simply gone.

    Runs `ip -4 monitor address` on a daemon thread. If the subprocess dies it
    is restarted with a delay -- losing the monitor must degrade to probe-only
    detection, never kill the agent. Callback exceptions are logged and
    swallowed for the same reason.
    """

    def __init__(
        self,
        on_loss: Callable[[str], None],
        *,
        on_route_loss: Callable[[str], None] | None = None,
        restart_delay_s: float = 2.0,
    ):
        self._on_loss = on_loss
        self._on_route_loss = on_route_loss
        self._restart_delay_s = restart_delay_s
        self._stop = threading.Event()
        self._proc: subprocess.Popen[str] | None = None
        self._thread: threading.Thread | None = None
        # Cumulative respawn count, surfaced as a Datadog gauge: a flapping
        # `ip monitor` is a real degradation (probe-speed failover in the
        # gaps) that would otherwise be invisible from off the device.
        self.restarts = 0

    def start(self) -> None:
        if dry_run():
            log.info("[dry-run] address monitor not started")
            return
        self._thread = threading.Thread(target=self._run, name="zippie-addr-monitor", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        proc = self._proc
        if proc is not None:
            proc.terminate()

    @property
    def alive(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def _dispatch(self, line: str) -> None:
        """Route one monitor line to the matching callback, crash-proof."""
        ifname = parse_addr_deleted(line)
        cb = self._on_loss
        if not ifname and self._on_route_loss is not None:
            ifname = parse_default_route_deleted(line)
            cb = self._on_route_loss
        if not ifname:
            return
        try:
            cb(ifname)
        except Exception:  # monitor must outlive callback bugs
            log.exception("loss callback failed for %s", ifname)

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                self._proc = subprocess.Popen(
                    ["ip", "-4", "monitor", "address", "route"],
                    stdout=subprocess.PIPE,
                    stderr=subprocess.DEVNULL,
                    text=True,
                )
            except OSError as exc:
                log.error("address monitor cannot start ip: %s", exc)
                if self._stop.wait(self._restart_delay_s):
                    return
                continue
            assert self._proc.stdout is not None
            for line in self._proc.stdout:
                if self._stop.is_set():
                    break
                self._dispatch(line)
            self._proc.wait()
            if not self._stop.is_set():
                self.restarts += 1
                log.warning(
                    "ip monitor exited (rc=%s); restarting in %.1fs - "
                    "address-loss detection degraded to probes until it is back",
                    self._proc.returncode,
                    self._restart_delay_s,
                )
                if self._stop.wait(self._restart_delay_s):
                    return


def _netifd_interfaces() -> list[dict[str, Any]]:
    proc = run(["ubus", "call", "network.interface", "dump"], check=False)
    try:
        data = json.loads(proc.stdout or "{}")
    except json.JSONDecodeError:
        return []
    return data.get("interface", [])


def netifd_status(logical: str) -> dict[str, Any] | None:
    """What netifd says about one logical interface, or None if it has none."""
    return next((i for i in _netifd_interfaces() if i.get("interface") == logical), None)


def netifd_renew_logical(logical: str) -> None:
    run_or_dry(["ubus", "call", f"network.interface.{logical}", "renew"], check=False)


def netifd_up(logical: str) -> bool:
    proc = run_or_dry(["ubus", "call", f"network.interface.{logical}", "up"], check=False)
    return proc.returncode == 0


def netifd_restart(logical: str) -> bool:
    """Down and up. False when the up was refused, which leaves it down.

    One command, so that the up still comes when this process is killed in between.
    """
    script = 'ubus call "$1" down >/dev/null 2>&1; exec ubus call "$1" up >/dev/null 2>&1'
    proc = run_or_dry(["sh", "-c", script, "restart", f"network.interface.{logical}"], check=False)
    return proc.returncode == 0


def netifd_logical_for(ifname: str) -> str | None:
    """netifd logical interface name whose l3_device is `ifname`, else None."""
    for item in _netifd_interfaces():
        if item.get("l3_device") == ifname or item.get("device") == ifname:
            name = item.get("interface")
            # loopback / lan are never bond uplinks; refuse rather than renew them
            if name and name not in {"loopback", "lan", "guest"}:
                return str(name)
    return None


def netifd_renew(ifname: str) -> bool:
    """Ask netifd to re-run DHCP for the uplink riding `ifname`.

    The recovery half of route-loss handling: after an upstream renumber the
    lease is still valid, so netifd never re-adds the default route on its
    own - a renew is the ONLY thing that heals it short of a human running
    `ifup wan` (three live incidents, 2026-07-30, #2106).
    """
    logical = netifd_logical_for(ifname)
    if not logical:
        log.warning("route-loss renew: no netifd interface found for %s", ifname)
        return False
    run_or_dry(["ubus", "call", f"network.interface.{logical}", "renew"], check=False)
    log.warning("route-loss recovery: requested DHCP renew of %s (%s)", logical, ifname)
    return True


def link_has_default(ifname: str) -> bool:
    """True if the MAIN table holds a default route out of `ifname`."""
    proc = run(["ip", "-j", "route", "show", "default"], check=False)
    try:
        routes = json.loads(proc.stdout or "[]")
    except json.JSONDecodeError:
        return False
    return any(r.get("dev") == ifname for r in routes)


def netifd_bounce(ifname: str) -> bool:
    """Restart the netifd logical interface riding `ifname` (down + up).

    The escalation above renew: on GL firmware the uplink's default route is
    owned by their multi-WAN daemon (proto static, health-tracked), and a
    DHCP renew alone does NOT make it re-install the route - measured live
    2026-07-30 20:13Z: renew acknowledged, route absent 8 minutes until a
    manual ifup. A bounce is what ifup does; for an uplink with no default
    route there is nothing left to disrupt.
    """
    logical = netifd_logical_for(ifname)
    if not logical:
        log.warning("route-loss bounce: no netifd interface found for %s", ifname)
        return False
    run_or_dry(["ubus", "call", f"network.interface.{logical}", "down"], check=False)
    run_or_dry(["ubus", "call", f"network.interface.{logical}", "up"], check=False)
    log.warning("route-loss recovery ESCALATED: bounced %s (%s)", logical, ifname)
    note_reload(f"bounced {logical}")
    return True


def resolver_service_running(service: str, timeout_s: float = 2.0) -> bool:
    service = (service or "").strip()
    if not service:
        return True
    if dry_run():
        return True
    if not os.access(service, os.X_OK):
        return False
    try:
        proc = run_or_dry([service, "status"], check=False, timeout=timeout_s)
    except NetError:
        return False
    return getattr(proc, "returncode", 1) == 0


def resolver_port_answers(
    host: str = "127.0.0.1",
    port: int = 53,
    timeout_s: float = 2.0,
) -> bool:
    import socket

    query = b"\x12\x34\x01\x00\x00\x01\x00\x00\x00\x00\x00\x00\x00\x00\x01\x00\x01"
    sock = None
    try:
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.settimeout(timeout_s)
        sock.sendto(query, (host, port))
        data, _ = sock.recvfrom(512)
        return bool(data)
    except OSError:
        return False
    finally:
        if sock is not None:
            try:
                sock.close()
            except OSError:
                pass


def _dns_question(name: str) -> bytes:
    labels = [part for part in name.strip(".").split(".") if part]
    if not labels or any(not 0 < len(part) < 64 for part in labels):
        raise ValueError(f"not a DNS name: {name!r}")
    wire = b"".join(bytes([len(part)]) + part.encode("ascii") for part in labels)
    return wire + b"\x00\x00\x01\x00\x01"


def _dns_ask(host: str, port: int, name: str, timeout_s: float) -> tuple[int, int] | None:
    """One real lookup: the reply's code and its number of answers, or None for
    silence, a wrong transaction id, or something that is not a reply."""
    import secrets
    import socket

    question = _dns_question(name)
    txid = secrets.token_bytes(2)
    sock = None
    try:
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.settimeout(timeout_s)
        sock.sendto(txid + b"\x01\x00\x00\x01\x00\x00\x00\x00\x00\x00" + question, (host, port))
        data, _ = sock.recvfrom(512)
    except OSError:
        return None
    finally:
        if sock is not None:
            try:
                sock.close()
            except OSError:
                pass
    if len(data) < 12 or data[:2] != txid or not data[2] & 0x80:
        return None
    return data[3] & 0x0F, int.from_bytes(data[6:8], "big")


def resolver_query_answers(
    host: str = "127.0.0.1",
    port: int = 5342,
    name: str = "example.com",
    timeout_s: float = 2.0,
) -> bool:
    """Does a real lookup through the resolver client's own listener succeed?

    `resolver_port_answers` sends the root name, which a forwarder can answer
    without asking its upstream, so it passed all three times the client wedged
    on 2026-12-21 (every forwarded query timing out while the process ran). This
    asks for a name that exists: the code must be NOERROR and there must be an
    answer. "No such name", SERVFAIL, REFUSED, a wrong id, or silence is a
    failure.

    NEVER POINT THIS AT PORT 53. dnsmasq answers a repeated name from memory for
    as long as it lives, also while the client behind it hangs (#729).
    """
    reply = _dns_ask(host, port, name, timeout_s)
    return reply is not None and reply[0] == 0 and reply[1] > 0


def client_names_answer(
    host: str = "127.0.0.1",
    port: int = 53,
    name: str = "example.com",
    timeout_s: float = 2.0,
) -> bool:
    """Does a name resolve where a client behind the router asks for it (#729)?

    dnsmasq remembers answers, so each question is for a name nobody asked
    before. "No such name" is then the good answer: somebody beyond dnsmasq gave
    it. SERVFAIL, REFUSED, a wrong id, or silence is a failure.
    """
    import secrets

    reply = _dns_ask(host, port, f"{secrets.token_hex(8)}.{name}", timeout_s)
    return reply is not None and reply[0] in (0, 3)


# Bumped whenever the agent itself reloads the network or the firewall. The
# resolver client's upstream connections do not survive either, so the watchdog
# kicks it once afterwards instead of waiting for the failure window to fill.
_reload_events = 0


def note_reload(reason: str) -> None:
    global _reload_events
    _reload_events += 1
    log.info("resolver: agent reloaded network or firewall (%s)", reason)


class ResolverWatchdog:
    def __init__(
        self,
        kicker_or_service=None,
        *,
        kicker=None,
        service: str = "",
        interval_s: float = 30.0,
        query_timeout_s: float = 2.0,
        consecutive_failures_threshold: int = 2,
        cooldown_s: float = 300.0,
        clock: Callable[[], float] = time.monotonic,
        service_check: Callable[[], bool] | None = None,
        port_check: Callable[[], bool] | None = None,
        upstream_check: Callable[[], bool] | None = None,
        upstream_host: str = "127.0.0.1",
        upstream_port: int = 5342,
        upstream_name: str = "example.com",
        upstream_interval_s: float = 60.0,
        upstream_window_s: float = 300.0,
        upstream_failures: int = 3,
        names_check: Callable[[], bool] | None = None,
        names_interval_s: float = 300.0,
        reload_counter: Callable[[], int] | None = None,
        reload_kick_min_interval_s: float = 60.0,
    ) -> None:
        if kicker is None and hasattr(kicker_or_service, "kick"):
            kicker = kicker_or_service
            if not service and getattr(kicker, "service", None):
                service = kicker.service
        elif isinstance(kicker_or_service, (str, os.PathLike)):
            service = str(kicker_or_service)
        self.service = (service or "").strip()
        self.kicker = kicker
        self.interval_s = max(0.0, float(interval_s))
        self.query_timeout_s = max(0.1, float(query_timeout_s))
        self.threshold = max(1, int(consecutive_failures_threshold))
        self.cooldown_s = max(0.0, float(cooldown_s))
        self._clock = clock
        self._last_check_time: float | None = None
        self._consecutive_failures = 0
        self._last_restart: float | None = None
        self._last_check_ok: bool | None = None
        self._last_failure: str | None = None
        self._last_result: str = "unknown"
        self.restart_count = 0
        self.checks = 0
        self.failures = 0
        if service_check is None:

            def service_check() -> bool:
                return resolver_service_running(self.service, timeout_s=self.query_timeout_s)

        if port_check is None:

            def port_check() -> bool:
                return resolver_port_answers("127.0.0.1", 53, timeout_s=self.query_timeout_s)

        self._service_check = service_check
        self._port_check = port_check
        # The upstream probe: a real query through the client's own listener,
        # judged over a window because the client has wedged and then cleared
        # itself within two minutes. Failures in the window, not one probe.
        self.upstream_interval_s = max(1.0, float(upstream_interval_s))
        self.upstream_window_s = max(self.upstream_interval_s, float(upstream_window_s))
        self.upstream_failures = max(1, int(upstream_failures))
        self._upstream_log: list[tuple[float, bool]] = []
        self._last_upstream_probe: float | None = None
        self.upstream_last_ok: bool | None = None
        if upstream_check is None and upstream_name:

            def upstream_check() -> bool:
                return resolver_query_answers(
                    upstream_host, upstream_port, upstream_name, timeout_s=self.query_timeout_s
                )

        self._upstream_check = upstream_check
        # The client's side of the same question, through dnsmasq on port 53. It
        # is shown and logged and restarts nothing: the client it would kick may
        # be healthy while dnsmasq is what fails.
        if names_check is None and upstream_name:

            def names_check() -> bool:
                return client_names_answer(
                    "127.0.0.1", 53, upstream_name, timeout_s=self.query_timeout_s
                )

        self._names_check = names_check
        # Every question is a new name in the resolver's log: about 8,600 a month
        # at five minutes, 43,000 at the upstream question's one.
        self.names_interval_s = max(1.0, float(names_interval_s))
        self._last_names_probe: float | None = None
        self.names_ok: bool | None = None
        self._reload_counter = reload_counter or (lambda: _reload_events)
        self._reloads_acted_on = self._reload_counter()
        self.reload_kick_min_interval_s = max(0.0, float(reload_kick_min_interval_s))
        self._last_reload_kick: float | None = None

    @property
    def last_check(self) -> bool | None:
        return self._last_check_ok

    @property
    def last_check_ok(self) -> bool | None:
        return self._last_check_ok

    @property
    def last_result(self) -> str:
        return self._last_result

    @property
    def last_failure(self) -> str | None:
        return self._last_failure

    @property
    def consecutive_failures(self) -> int:
        return self._consecutive_failures

    @property
    def restarts(self) -> int:
        return self.restart_count

    @property
    def last_restart(self) -> float | None:
        return self._last_restart

    def _do_check(self, now: float) -> bool:
        self.checks += 1
        failed = None
        service_ok = self._service_check()
        if not service_ok:
            failed = "service not running"
        else:
            port_ok = self._port_check()
            if not port_ok:
                failed = "port 53 not answering"
        if failed is None:
            self._consecutive_failures = 0
            self._last_check_ok = True
            self._last_failure = None
            self._last_result = "ok"
            return True
        self._consecutive_failures += 1
        self._last_check_ok = False
        self._last_failure = failed
        self._last_result = failed
        self.failures += 1
        log.warning("resolver watchdog check failed: %s", failed)
        if self._consecutive_failures >= self.threshold:
            if self._restart(now, failed):
                self._consecutive_failures = 0
        return False

    def _kick(self, reason: str) -> bool:
        if self.kicker is None:
            return True
        try:
            return bool(self.kicker.kick(f"watchdog: {reason}"))
        except Exception:
            log.exception("resolver watchdog kick failed")
            return False

    def _restart(self, now: float, reason: str) -> bool:
        """Kick the client unless one was kicked inside the cooldown. True when
        the cooldown allowed an attempt, whether or not the restart took."""
        if self._last_restart is not None and now - self._last_restart < self.cooldown_s:
            log.debug("resolver watchdog restart suppressed by cooldown")
            return False
        self._last_restart = now
        if self._kick(reason):
            self.restart_count += 1
            log.warning("resolver_watchdog_restart: %s", reason)
        return True

    def _names_tick(self, now: float) -> None:
        if self._names_check is None:
            return
        # The questions run in the agent's control loop, and an unanswered one
        # holds it for the whole timeout. So this one never shares a tick with
        # the upstream's.
        if self._last_upstream_probe == now:
            return
        if (
            self._last_names_probe is not None
            and now - self._last_names_probe < self.names_interval_s
        ):
            return
        self._last_names_probe = now
        before, self.names_ok = self.names_ok, bool(self._names_check())
        if not self.names_ok:
            log.warning("resolver: names do not resolve for clients behind the router")
        elif before is False:
            log.info("resolver: names resolve again for clients behind the router")

    def _upstream_tick(self, now: float) -> None:
        if self._upstream_check is None:
            return
        if (
            self._last_upstream_probe is not None
            and now - self._last_upstream_probe < self.upstream_interval_s
        ):
            return
        self._last_upstream_probe = now
        ok = bool(self._upstream_check())
        self.upstream_last_ok = ok
        horizon = now - self.upstream_window_s
        self._upstream_log = [(t, r) for t, r in self._upstream_log if t > horizon]
        self._upstream_log.append((now, ok))
        failed = sum(1 for _, r in self._upstream_log if not r)
        if ok:
            return
        log.warning("resolver upstream query failed (%d in the window)", failed)
        if failed >= self.upstream_failures and self._restart(
            now,
            f"upstream query failed {failed} of {len(self._upstream_log)} probes "
            f"in {int(self.upstream_window_s)}s",
        ):
            self._upstream_log = []

    def _reload_tick(self, now: float) -> None:
        seen = self._reload_counter()
        if seen == self._reloads_acted_on:
            return
        if (
            self._last_reload_kick is not None
            and now - self._last_reload_kick < self.reload_kick_min_interval_s
        ):
            return
        self._reloads_acted_on = seen
        self._last_reload_kick = now
        if self._kick("the agent reloaded the network or firewall"):
            self.restart_count += 1
            self._last_restart = now
            log.warning("resolver_watchdog_restart: agent reloaded the network or firewall")

    def check(self, now: float | None = None) -> bool:
        if now is None:
            now = self._clock()
        return self._do_check(now)

    def tick(self, now: float | None = None, force: bool = False) -> bool:
        if now is None:
            now = self._clock()
        if (
            not force
            and self._last_check_time is not None
            and now - self._last_check_time < self.interval_s
        ):
            return False
        self._last_check_time = now
        before = self.restart_count
        self.check(now=now)
        self._upstream_tick(now)
        self._names_tick(now)
        self._reload_tick(now)
        return self.restart_count > before

    def run_once(self, now: float | None = None, force: bool = True) -> bool:
        return self.tick(now=now, force=force)

    def poll(self, now: float | None = None) -> bool:
        return self.tick(now=now)

    def start(self) -> None:
        self._stop = threading.Event()

        def _loop():
            while not self._stop.is_set():
                self.poll()
                self._stop.wait(self.interval_s or 1.0)

        self._thread = threading.Thread(target=_loop, name="zippie-resolver-watchdog", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        ev = getattr(self, "_stop", None)
        if ev is not None:
            ev.set()

    @property
    def alive(self) -> bool:
        t = getattr(self, "_thread", None)
        return t is not None and t.is_alive()


# Aliases for naming variants a caller might use.
ResolverHealthWatchdog = ResolverWatchdog
DNSWatchdog = ResolverWatchdog
ResolverMonitor = ResolverWatchdog
