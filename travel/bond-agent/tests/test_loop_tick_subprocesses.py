"""Regression tests for steady-state per-tick subprocess counts and cache invalidation."""

from __future__ import annotations

import json
import os
import subprocess
import time
from pathlib import Path
from unittest import mock

from zippie import agent as agent_mod
from zippie import net, tunnel, wifi, wifi_uci
from zippie.config import parse_config
from zippie.leg_roster import LegRoster, MemoryRosterHost
from zippie.models import CostClass, PathConfig, PathMatch, PathRuntime, PathState
from zippie.store import LegStore

AP_BSSID = "00:00:5E:00:53:01"  # leak-guard-allow: RFC 7042 documentation MAC


class _FakeStats:
    def __init__(self) -> None:
        self.delivered = 100
        self.delivered_bytes = 200_000


class _FakeReassembler:
    def __init__(self) -> None:
        self.stats = _FakeStats()


class _FakeTransport:
    def __init__(self) -> None:
        self.reassembler = _FakeReassembler()
        self.links: dict[int, object] = {}

    def link_rtt_ms(self, pid: int) -> float:
        return 25.0

    def link_loss_pct(self, pid: int) -> float:
        return 0.0

    def link_loss_resolution_pct(self, pid: int) -> float:
        return 1.0

    def link_rx_age_s(self, pid: int) -> float:
        return 0.1

    def link_alive(self, pid: int) -> bool:
        return True

    def link_has_ever_answered(self, pid: int) -> bool:
        return True

    def link_is_silent(self, pid: int) -> bool:
        return False

    def link_bytes(self) -> dict[int, tuple[int, int]]:
        return {0: (100_000, 50_000), 1: (100_000, 50_000)}

    def add_link(self, endpoint, *args, **kw) -> None:
        self.links[getattr(endpoint, "path_id", 0)] = endpoint

    def remove_link(self, pid: int) -> None:
        self.links.pop(pid, None)

    def set_link_weight(self, pid: int, weight: int) -> None:
        pass

    def set_link_health(self, pid: int, healthy: bool) -> None:
        pass

    def set_link_rtt_ms(self, pid: int, rtt_ms: float | None) -> None:
        pass

    def set_weights(self, weights: dict[int, int]) -> None:
        pass

    def send_keepalives(self) -> None:
        pass

    def stats_dict(self) -> dict:
        return {"delivered": self.reassembler.stats.delivered}

    def close(self) -> None:
        pass


def _make_packet_agent(tmp_path: Path) -> tuple[agent_mod.BondAgent, _FakeTransport]:
    cfg = parse_config(
        {
            "agent": {
                "private_key": "cHJpdi1rZXk=",
                "state_dir": str(tmp_path / "state"),
                "run_dir": str(tmp_path / "run"),
            },
            "home": {
                "endpoint": "203.0.113.10:51900",
                "server_public_key": "c2VydmVy",
                "address_cidr": "198.51.100.10/24",
                "tunnel_ip": "198.51.100.1",
                "ports": [51900],
            },
            "policy": {
                "datapath": "packet",
                "transport_port": 51830,
                "mode": "aggregate",
                "shaper_auto_rate": True,
            },
            "paths": [
                {"name": "ethernet", "interface": "eth0", "tier": 1},
                {
                    "name": "hotspot",
                    "interface": "apclix0",
                    "tier": 1,
                    "cost_class": "metered",
                    "free_ssids": ["HouseAP"],
                },
            ],
        }
    )
    ag = agent_mod.BondAgent(cfg)
    tr = _FakeTransport()
    ag._transport = tr
    ag._transport_ids = {"ethernet": 0, "hotspot": 1}
    ag._transport_links = {0, 1}
    for path in ag.paths:
        path.state = PathState.UP
        path.rx_bps = 4_000_000.0
        path.tx_bps = 1_000_000.0
    ag._home_ip = "203.0.113.10"
    ag._home_ip_at = time.monotonic()
    return ag, tr


# ------------------------------------------------------------ wifi.py guards
def test_pending_ssid_paths_skips_list_links_when_no_ssid_paths(monkeypatch):
    calls: list[str] = []
    monkeypatch.setattr(net, "list_links", lambda: calls.append("list_links") or [])

    paths = [
        PathConfig(name="eth", match=PathMatch(type="interface", interface="eth0")),
        PathConfig(
            name="disabled_wifi",
            enabled=False,
            match=PathMatch(type="ssid", ssid="CoffeeNet"),
        ),
    ]
    assert wifi._pending_ssid_paths(paths) == []
    assert calls == []


def test_auto_join_nmcli_skips_scan_and_list_links_without_ssid_paths(monkeypatch):
    calls: list[str] = []
    monkeypatch.setattr(wifi, "detect_backend", lambda: "nmcli")
    monkeypatch.setattr(net, "list_links", lambda: calls.append("list_links") or [])
    monkeypatch.setattr(wifi, "scan_ssids", lambda: calls.append("scan_ssids") or set())

    paths = [PathConfig(name="eth", match=PathMatch(type="interface", interface="eth0"))]
    wifi.auto_join_configured(paths, {})
    assert calls == []


def test_auto_join_nmcli_skips_scan_when_ssid_already_joined(monkeypatch):
    calls: list[str] = []
    monkeypatch.setattr(wifi, "detect_backend", lambda: "nmcli")
    monkeypatch.setattr(
        net,
        "list_links",
        lambda: [
            net.LinkInfo(
                ifname="wlan0",
                operstate="UP",
                addr_info=[{"family": "inet", "local": "192.0.2.50"}],
                ssid="HotelWiFi",
                is_wireless=True,
            )
        ],
    )
    monkeypatch.setattr(wifi, "scan_ssids", lambda: calls.append("scan_ssids") or set())

    paths = [PathConfig(name="wifi0", match=PathMatch(type="ssid", ssid="HotelWiFi"))]
    wifi.auto_join_configured(paths, {})
    assert calls == []


def test_auto_join_nmcli_still_joins_pending_ssid(monkeypatch):
    joined: list[str] = []
    monkeypatch.setattr(wifi, "detect_backend", lambda: "nmcli")
    monkeypatch.setattr(net, "list_links", lambda: [])
    monkeypatch.setattr(wifi, "scan_ssids", lambda: {"HotelWiFi"})
    monkeypatch.setattr(wifi, "ensure_connection_profile", lambda ssid, psk: None)
    monkeypatch.setattr(wifi, "try_join_ssid", lambda ssid: joined.append(ssid) or True)

    paths = [PathConfig(name="wifi0", match=PathMatch(type="ssid", ssid="HotelWiFi"))]
    wifi.auto_join_configured(paths, {"HotelWiFi": "secret"})
    assert joined == ["HotelWiFi"]


# ------------------------------------------------------- leg_roster.py cache
def test_leg_roster_skips_wired_legs_and_shares_station_info_cache(tmp_path):
    station_calls: list[str] = []

    class _CountingHost(MemoryRosterHost):
        def station_info(self, iface: str):
            station_calls.append(iface)
            return super().station_info(iface)

    links = [
        net.LinkInfo(
            ifname="eth0",
            operstate="UP",
            addr_info=[{"family": "inet", "local": "192.0.2.10"}],
            is_wireless=False,
        ),
        net.LinkInfo(
            ifname="apclix0",
            operstate="UP",
            addr_info=[{"family": "inet", "local": "198.51.100.20"}],
            ssid="HouseAP",
            is_wireless=True,
        ),
    ]
    host = _CountingHost(
        links=links,
        gateways={"eth0": "192.0.2.1", "apclix0": "198.51.100.1"},
        stations={
            "apclix0": wifi_uci.StationInfo(mode="Client", ssid="HouseAP", access_point=AP_BSSID)
        },
    )
    paths = [
        PathRuntime(
            name="ethernet",
            config=PathConfig(name="ethernet", match=PathMatch(type="interface", interface="eth0")),
        ),
        PathRuntime(
            name="hotspot",
            config=PathConfig(
                name="hotspot",
                match=PathMatch(type="interface", interface="apclix0"),
                cost_class=CostClass.METERED,
                free_ssids=("HouseAP",),
            ),
        ),
    ]
    roster = LegRoster(paths, leg_store=LegStore(str(tmp_path / "state")), host=host)
    roster.match(paths)

    cache: dict[str, wifi_uci.StationInfo | None] = {}
    roster.apply_auto_labels(paths, station_cache=cache)
    roster.apply_auto_cost_class(paths, station_cache=cache)

    assert station_calls == ["apclix0"]
    assert paths[0].auto_label is None
    assert paths[1].auto_label == "Wi-Fi Repeater - HouseAP"
    assert paths[1].auto_cost_class is CostClass.FREE


def test_leg_roster_falls_back_to_station_info_without_prior_match(tmp_path):
    station_calls: list[str] = []

    class _CountingHost(MemoryRosterHost):
        def station_info(self, iface: str):
            station_calls.append(iface)
            return super().station_info(iface)

    host = _CountingHost(
        stations={
            "apclix0": wifi_uci.StationInfo(mode="Client", ssid="HouseAP", access_point=AP_BSSID)
        }
    )
    paths = [
        PathRuntime(
            name="hotspot",
            config=PathConfig(
                name="hotspot",
                match=PathMatch(type="interface", interface="apclix0"),
                cost_class=CostClass.METERED,
                free_ssids=("HouseAP",),
            ),
            interface="apclix0",
        )
    ]
    roster = LegRoster(paths, leg_store=LegStore(str(tmp_path / "state")), host=host)
    roster.apply_auto_labels(paths)
    roster.apply_auto_cost_class(paths)

    assert station_calls == ["apclix0", "apclix0"]
    assert paths[0].auto_label == "Wi-Fi Repeater - HouseAP"
    assert paths[0].auto_cost_class is CostClass.FREE


# ------------------------------------------------ net.default_route_snapshot
def test_default_route_snapshot_reuses_single_read_and_invalidates_on_replace(monkeypatch):
    route_reads = 0
    current_routes = [
        {"dev": "pbz0", "metric": 1},
        {"dev": "eth0", "gateway": "192.0.2.1", "metric": 10},
    ]

    def fake_run(args, **kw):
        nonlocal route_reads
        if args == ["ip", "-j", "route", "show", "default"]:
            route_reads += 1
            return subprocess.CompletedProcess(args, 0, json.dumps(current_routes), "")
        return subprocess.CompletedProcess(args, 0, "", "")

    monkeypatch.setattr(net, "run", fake_run)
    monkeypatch.setattr(net, "run_or_dry", fake_run)

    with net.default_route_snapshot():
        assert net.wan_gateways() == {"eth0": "192.0.2.1"}
        assert net.link_gateway("eth0") == "192.0.2.1"
        assert (
            net.foreign_default_route_exists("pb", exclude_interfaces=frozenset({"eth0"})) is False
        )
        assert route_reads == 1

        # Replacing the multipath route invalidates the snapshot so a follow-up read refreshes.
        current_routes = [
            {"dev": "pbz0", "metric": 1},
            {"dev": "eth1", "gateway": "198.51.100.1", "metric": 10},
        ]
        net.ip_route_replace_multipath([("pbz0", 100)])
        assert net.wan_gateways() == {"eth1": "198.51.100.1"}
        assert route_reads == 2


def test_default_route_snapshot_failure_stays_fail_safe(monkeypatch):
    route_reads = 0

    def fake_run(args, **kw):
        nonlocal route_reads
        route_reads += 1
        return subprocess.CompletedProcess(args, 127, "", "ip: not found")

    monkeypatch.setattr(net, "run", fake_run)

    with net.default_route_snapshot():
        assert net.wan_gateways() == {}
        assert net.foreign_default_route_exists("pb") is True
        assert route_reads == 1


# ----------------------------------------- end-to-end steady-state loop_once
_STEADY_STATE_IP_ADDR_JSON = json.dumps(
    [
        {
            "ifname": "eth0",
            "operstate": "UP",
            "addr_info": [{"family": "inet", "local": "192.0.2.10"}],
        },
        {
            "ifname": "apclix0",
            "operstate": "UP",
            "addr_info": [{"family": "inet", "local": "198.51.100.20"}],
        },
    ]
)
_STEADY_STATE_IP_ROUTE_DEFAULT_JSON = json.dumps(
    [
        {"dev": "pbz0", "metric": 1},
        {"dev": "eth0", "gateway": "192.0.2.1", "metric": 10},
        {"dev": "apclix0", "gateway": "198.51.100.1", "metric": 20},
    ]
)
_STEADY_STATE_IWINFO_APCLIX0 = (
    f'apclix0   ESSID: "HouseAP"\n          Mode: Client\n          Access Point: {AP_BSSID}\n'
)
_STEADY_STATE_TC_CAKE_PBZ0 = "qdisc cake 800b: root refcnt 2 bandwidth 1700Kbit besteffort\n"
_STEADY_STATE_TC_CAKE_IFB = "qdisc cake 800c: root refcnt 2 bandwidth 6800Kbit besteffort\n"


def _steady_state_run_response(args: list[str]) -> subprocess.CompletedProcess[str]:
    if args[:3] == ["ip", "-j", "addr"]:
        return subprocess.CompletedProcess(args, 0, _STEADY_STATE_IP_ADDR_JSON, "")
    if args == ["ip", "-j", "route", "show", "default"]:
        return subprocess.CompletedProcess(args, 0, _STEADY_STATE_IP_ROUTE_DEFAULT_JSON, "")
    if args[:1] == ["iwinfo"]:
        if args[1] == "apclix0":
            return subprocess.CompletedProcess(args, 0, _STEADY_STATE_IWINFO_APCLIX0, "")
        return subprocess.CompletedProcess(args, 1, "", "No such wireless device")
    if args[:4] == ["tc", "qdisc", "show", "dev"]:
        out = _STEADY_STATE_TC_CAKE_IFB if "ifb4" in args[4] else _STEADY_STATE_TC_CAKE_PBZ0
        return subprocess.CompletedProcess(args, 0, out, "")
    return subprocess.CompletedProcess(args, 0, "", "")


def _steady_state_isdir(orig_isdir):
    def fake_isdir(p):
        if str(p) == "/sys/class/net/apclix0/wireless":
            return True
        if str(p) == "/sys/class/net/eth0/wireless":
            return False
        return orig_isdir(p)

    return fake_isdir


def _steady_state_path_exists(orig_exists):
    def fake_path_exists(self_p):
        if str(self_p) == "/sys/class/net/pbz0":
            return True
        return orig_exists(self_p)

    return fake_path_exists


def _steady_state_which(cmd: str) -> str | None:
    if cmd == "nmcli":
        return None
    return f"/usr/sbin/{cmd}"


def test_loop_once_steady_state_subprocess_counts(tmp_path):
    ag, tr = _make_packet_agent(tmp_path)
    calls: list[list[str]] = []
    wg_writes = 0

    def fake_run(args, check=True, timeout=10, **kw):
        calls.append(list(args))
        return _steady_state_run_response(list(args))

    def fake_write_wg_config(path, **kw):
        nonlocal wg_writes
        wg_writes += 1
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        Path(path).write_text("[Interface]\n")

    with (
        mock.patch.object(net, "run", side_effect=fake_run),
        mock.patch.object(net, "run_or_dry", side_effect=fake_run),
        mock.patch.object(net, "which", side_effect=_steady_state_which),
        mock.patch.object(net, "dry_run", return_value=False),
        mock.patch.object(net, "link_is_up", return_value=True),
        mock.patch.object(net, "write_wg_config", side_effect=fake_write_wg_config),
        mock.patch.object(wifi_uci, "uci_available", return_value=True),
        mock.patch.object(os.path, "isdir", side_effect=_steady_state_isdir(os.path.isdir)),
        mock.patch.object(Path, "exists", _steady_state_path_exists(Path.exists)),
        mock.patch.object(ag._isp_name_resolver, "update", return_value={}),
        mock.patch.object(ag, "sample_counters"),
        mock.patch.object(ag, "_sync_bootstrap_probe"),
        mock.patch.object(ag, "_sync_idle_cadence"),
    ):
        # Warm-up ticks establish the route, shaper, and tunnel memos.
        for _ in range(3):
            tr.reassembler.stats.delivered += 20
            tr.reassembler.stats.delivered_bytes += 50_000
            ag.loop_once()

        # Measure a steady-state tick.
        calls.clear()
        wg_writes = 0
        tr.reassembler.stats.delivered += 20
        tr.reassembler.stats.delivered_bytes += 50_000
        ag.loop_once()

    assert wg_writes == 0
    assert ["iwinfo", "eth0", "info"] not in calls
    # One iwinfo from list_links (wifi_ssid) + one shared between auto_label and auto_cost_class.
    assert calls.count(["iwinfo", "apclix0", "info"]) == 2
    assert calls.count(["ip", "-j", "route", "show", "default"]) == 1
    assert not [c for c in calls if c[0] == "tc"]
    assert not [c for c in calls if c[:3] == ["ip", "route", "replace"]]


# ------------------------------------------------- invalidation & retry cases
def test_packet_tunnel_reinstalls_on_rebuild_and_retries_on_route_failure(tmp_path, monkeypatch):
    ag, _ = _make_packet_agent(tmp_path)
    writes: list[str] = []
    routes: list[list[str]] = []
    route_rc = 1
    started_flag = False

    def fake_write(path, **kw):
        writes.append(path)
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        Path(path).write_text("[Interface]\n")

    def fake_run_or_dry(args, check=False, **kw):
        routes.append(list(args))
        return subprocess.CompletedProcess(args, route_rc, "", "")

    monkeypatch.setattr(net, "dry_run", lambda: False)
    monkeypatch.setattr(net, "write_wg_config", fake_write)
    monkeypatch.setattr(net, "run_or_dry", fake_run_or_dry)
    monkeypatch.setattr(tunnel, "bring_up_if_needed", lambda *a, **k: started_flag)
    monkeypatch.setattr(ag, "_ensure_bond_shaped", lambda: None)

    # First pass: route replace fails, so next pass must retry it (while not rewriting conf).
    ag._ensure_packet_tunnel()
    assert len(writes) == 1
    assert len(routes) == 1

    route_rc = 0
    ag._ensure_packet_tunnel()
    assert len(writes) == 1
    assert len(routes) == 2

    # Unchanged pass with successful route: skips both conf write and route replace.
    ag._ensure_packet_tunnel()
    assert len(writes) == 1
    assert len(routes) == 2

    # Tunnel rebuilt (started=True): must reinstall tunnel_ip/32 route and clear pin memo.
    ag._pinned_packet_endpoint = ("203.0.113.10", "eth0", "192.0.2.1")
    started_flag = True
    ag._ensure_packet_tunnel()
    assert len(routes) == 3
    assert ag._pinned_packet_endpoint is None


def test_pin_packet_endpoint_memoizes_retries_on_failure_and_clears_on_uplink_loss(
    tmp_path, monkeypatch
):
    ag, _ = _make_packet_agent(tmp_path)
    ag.paths[0].interface = "eth0"
    ag.paths[0].effective_weight = 100
    ag.paths[1].interface = "apclix0"
    ag.paths[1].effective_weight = 50

    pins: list[tuple[str, str, str | None]] = []
    pin_ok = False

    def fake_pin(host_ip, dev, gw):
        pins.append((host_ip, dev, gw))
        return pin_ok

    monkeypatch.setattr(net, "pin_host_route", fake_pin)
    monkeypatch.setattr(
        ag, "_default_gw", lambda iface: "192.0.2.1" if iface == "eth0" else "198.51.100.1"
    )
    monkeypatch.setattr(ag, "_install_default_route", lambda hops: None)
    monkeypatch.setattr(net, "netifd_renew", lambda iface: None)

    # Failed pin must not advance memo; next call retries.
    ag._pin_packet_endpoint()
    assert len(pins) == 1
    pin_ok = True
    ag._pin_packet_endpoint()
    assert len(pins) == 2

    # Steady state skips duplicate pin.
    ag._pin_packet_endpoint()
    assert len(pins) == 2

    # Address loss on eth0 clears the memo and re-pins via surviving apclix0.
    ag._on_uplink_addr_loss("eth0")
    assert len(pins) == 3
    assert pins[-1] == ("203.0.113.10", "apclix0", "198.51.100.1")

    # Route loss on apclix0 clears the memo so a subsequent pin runs again.
    ag._on_uplink_route_loss("apclix0")
    assert ag._pinned_packet_endpoint is None


def test_update_bond_shaper_rate_skips_tc_when_steady_and_retries_when_cake_missing(
    tmp_path, monkeypatch
):
    ag, _ = _make_packet_agent(tmp_path)
    ag.paths[0].effective_weight = 100
    ag.paths[1].effective_weight = 100

    cake_checks = 0
    cake_present = False
    applies: list[tuple[float, float]] = []

    def fake_is_cake():
        nonlocal cake_checks
        cake_checks += 1
        return cake_present

    monkeypatch.setattr(ag, "_bond_qdisc_is_cake", fake_is_cake)
    monkeypatch.setattr(ag, "_apply_shaper_rate", lambda d, u: applies.append((d, u)))

    # Cake missing: checks once, calls force_reapply(), does not apply.
    ag._update_bond_shaper_rate()
    assert cake_checks == 1
    assert applies == []

    # Cake appears: retries immediately on the next tick and applies.
    cake_present = True
    ag._update_bond_shaper_rate()
    assert cake_checks == 2
    assert len(applies) == 1

    # Steady state within hysteresis: skips _bond_qdisc_is_cake() entirely (zero tc calls).
    ag._update_bond_shaper_rate()
    ag._update_bond_shaper_rate()
    assert cake_checks == 2
    assert len(applies) == 1
