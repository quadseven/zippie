"""Concurrency, read-deduplication, and cache tests for status snapshots and LegStore."""

from __future__ import annotations

import json
import logging
import os
import threading
from pathlib import Path
from types import SimpleNamespace

from zippie import net
from zippie.agent import BondAgent
from zippie.config import parse_config
from zippie.models import PathState
from zippie.store import LegStore


def _make_agent(tmp_path: Path, paths: list[dict] | None = None) -> BondAgent:
    if paths is None:
        paths = [
            {"name": "cell", "interface": "eth0", "tier": 1, "cost_class": "metered"},
            {"name": "wan", "interface": "eth1", "tier": 1, "cost_class": "free"},
            {"name": "backup", "interface": "eth2", "tier": 2, "cost_class": "free"},
        ]
    cfg = parse_config(
        {
            "agent": {
                "private_key": "cGtleQ==",
                "state_dir": str(tmp_path / "state"),
                "run_dir": str(tmp_path / "run"),
                "dashboard_host": "127.0.0.1",
                "dashboard_port": 0,
            },
            "home": {
                "endpoint": "home.example:51900",
                "server_public_key": "c2VydmVy",
                "address_cidr": "198.51.100.10/24",
                "ports": [51900],
            },
            "policy": {"datapath": "packet", "transport_port": 51830, "mode": "aggregate"},
            "paths": paths,
        }
    )
    agent = BondAgent(cfg)
    agent.prepare_dirs()
    for p in agent.paths:
        p.interface = p.config.match.interface
        p.state = PathState.UP
        p.wg_iface = f"pbz-{p.name}"
        p.local_ip = "192.0.2.10"
    return agent


def test_status_snapshot_performs_io_outside_agent_lock(tmp_path, monkeypatch):
    """status_snapshot must release agent._lock before net/disk I/O."""
    agent = _make_agent(tmp_path)
    agent._leg_store.update("cell", {"tier": 2})

    lock_free: dict[str, list[bool]] = {
        "wan_gateways": [],
        "wg_peer_endpoint": [],
        "leg_store_load": [],
        "watchdog_facts": [],
    }

    def _record_lock(bucket: str) -> None:
        acquired = agent._lock.acquire(blocking=False)
        lock_free[bucket].append(acquired)
        if acquired:
            agent._lock.release()

    real_load = agent._leg_store.load
    real_watchdog = agent._watchdog_facts

    def _checking_gateways():
        _record_lock("wan_gateways")
        return {"eth0": "192.0.2.1"}

    def _checking_wg(iface: str):
        _record_lock("wg_peer_endpoint")
        return "203.0.113.5" if iface else None

    def _checking_load():
        _record_lock("leg_store_load")
        return real_load()

    def _checking_watchdog():
        _record_lock("watchdog_facts")
        return real_watchdog()

    monkeypatch.setattr(net, "wan_gateways", _checking_gateways)
    monkeypatch.setattr(net, "wg_peer_endpoint", _checking_wg)
    monkeypatch.setattr(agent._leg_store, "load", _checking_load)
    monkeypatch.setattr(agent, "_watchdog_facts", _checking_watchdog)

    snap = agent.status_snapshot()

    assert lock_free["wan_gateways"] == [True]
    assert lock_free["leg_store_load"] == [True]
    assert lock_free["watchdog_facts"] == [True]
    assert lock_free["wg_peer_endpoint"] == [True, True, True]
    assert len(snap.legs) == 3
    assert snap.legs[0].has_gateway is True
    assert snap.legs[1].has_gateway is False
    assert snap.legs[0].overrides == {"tier": 2}


def test_status_snapshot_io_does_not_block_concurrent_lock_acquirer(tmp_path, monkeypatch):
    """A failover thread acquiring agent._lock must not wait on slow status I/O."""
    agent = _make_agent(tmp_path)
    entered_io = threading.Event()
    release_io = threading.Event()
    snapshot_done = threading.Event()
    result_holder: list[object] = []

    def _slow_gateways():
        entered_io.set()
        release_io.wait(timeout=5.0)
        return {"eth0": "192.0.2.1"}

    monkeypatch.setattr(net, "wan_gateways", _slow_gateways)
    monkeypatch.setattr(net, "wg_peer_endpoint", lambda _iface: None)

    def _worker():
        result_holder.append(agent.status_snapshot())
        snapshot_done.set()

    thread = threading.Thread(target=_worker, daemon=True)
    thread.start()
    try:
        assert entered_io.wait(timeout=2.0)
        acquired = agent._lock.acquire(timeout=0.5)
        assert acquired, "agent._lock was held during wan_gateways() I/O"
        agent._lock.release()
    finally:
        release_io.set()
        thread.join(timeout=2.0)

    assert snapshot_done.is_set()
    assert len(result_holder) == 1


def test_status_snapshot_deduplicates_gateway_override_and_wg_reads(tmp_path, monkeypatch):
    """Multi-leg snapshot calls wan_gateways and LegStore.load once, wg once per distinct iface."""
    agent = _make_agent(tmp_path)
    agent.paths[1].wg_iface = agent.paths[0].wg_iface  # duplicate wg_iface
    agent.paths[2].wg_iface = None
    agent._leg_store.update("cell", {"carrier": "Example Mobile"})
    agent._leg_store.update("wan", {"tier": 3})

    gw_calls = 0
    load_calls = 0
    wg_calls: list[str] = []
    real_load = agent._leg_store.load

    def _counting_gateways():
        nonlocal gw_calls
        gw_calls += 1
        return {"eth0": "192.0.2.1", "eth2": "192.0.2.2"}

    def _counting_load():
        nonlocal load_calls
        load_calls += 1
        return real_load()

    def _counting_wg(iface: str):
        wg_calls.append(iface)
        return "203.0.113.10"

    monkeypatch.setattr(net, "wan_gateways", _counting_gateways)
    monkeypatch.setattr(agent._leg_store, "load", _counting_load)
    monkeypatch.setattr(net, "wg_peer_endpoint", _counting_wg)

    snap = agent.status_snapshot()

    assert gw_calls == 1
    assert load_calls == 1
    assert wg_calls == ["pbz-cell"]
    by_name = {leg.base["name"]: leg for leg in snap.legs}
    assert by_name["cell"].has_gateway is True
    assert by_name["wan"].has_gateway is False
    assert by_name["backup"].has_gateway is True
    assert by_name["cell"].peer_endpoint == "203.0.113.10"
    assert by_name["wan"].peer_endpoint == "203.0.113.10"
    assert by_name["backup"].peer_endpoint is None
    assert by_name["cell"].overrides == {"carrier": "Example Mobile"}
    assert by_name["wan"].overrides == {"tier": 3}
    assert by_name["backup"].overrides == {}


def test_status_snapshot_skips_wan_gateways_when_no_leg_has_interface(tmp_path, monkeypatch):
    """When no leg has a bound interface, status_snapshot skips wan_gateways()."""
    agent = _make_agent(tmp_path)
    for p in agent.paths:
        p.interface = None
        p.wg_iface = None

    gw_calls = 0

    def _counting_gateways():
        nonlocal gw_calls
        gw_calls += 1
        return {"eth0": "192.0.2.1"}

    monkeypatch.setattr(net, "wan_gateways", _counting_gateways)
    snap = agent.status_snapshot()

    assert gw_calls == 0
    assert all(leg.has_gateway is False for leg in snap.legs)


def test_path_status_preserves_direct_fallback_lookups(tmp_path, monkeypatch):
    """_path_status() still fetches gateways, wg peer, and overrides when called directly."""
    agent = _make_agent(tmp_path)
    agent._leg_store.update("cell", {"carrier": "Example Mobile"})
    monkeypatch.setattr(net, "wan_gateways", lambda: {"eth0": "192.0.2.1"})
    monkeypatch.setattr(net, "wg_peer_endpoint", lambda iface: f"198.51.100.7:{iface}")

    row = agent._path_status(agent.paths[0])

    assert row["has_gateway"] is True
    assert row["peer_endpoint"] == "198.51.100.7:pbz-cell"
    assert row["carrier"] == "Example Mobile"


def test_loop_once_builds_status_dict_once(tmp_path, monkeypatch):
    """loop_once() calls status_dict() once and reuses the dict for file + telemetry."""
    agent = _make_agent(tmp_path)
    for method in (
        "reconcile_dynamic_legs",
        "apply_leg_overrides",
        "roll_usage_period",
        "match_interfaces",
        "apply_auto_labels",
        "apply_auto_cost_class",
        "ensure_tunnels",
        "probe_paths",
        "sample_counters",
        "apply_policy",
        "_update_bond_shaper_rate",
        "sync_transport",
        "_resolve_home_ip",
        "_sync_bootstrap_probe",
    ):
        monkeypatch.setattr(agent, method, lambda *args, **kwargs: None)

    monkeypatch.setattr(agent._isp_name_resolver, "update", lambda _legs: {})

    status_calls = 0
    emitted: list[dict] = []
    written: list[dict | None] = []
    real_write = agent.write_status_file

    def _counting_status_dict():
        nonlocal status_calls
        status_calls += 1
        return {"version": "test", "tick": status_calls}

    def _recording_write(status=None):
        written.append(status)
        real_write(status)

    monkeypatch.setattr(agent, "status_dict", _counting_status_dict)
    monkeypatch.setattr(agent, "write_status_file", _recording_write)
    agent.telemetry = SimpleNamespace(emit_status=lambda doc: emitted.append(doc))

    agent.loop_once()

    assert status_calls == 1
    assert len(written) == 1
    assert len(emitted) == 1
    assert written[0] is emitted[0]
    on_disk = json.loads((tmp_path / "run" / "status.json").read_text(encoding="utf-8"))
    assert on_disk == {"version": "test", "tick": 1}


def test_leg_store_load_caches_by_stat_and_isolates_copies(tmp_path, monkeypatch):
    """LegStore.load() reuses parsed JSON when unchanged and returns isolated copies."""
    store = LegStore(tmp_path)
    store.update("cell", {"tier": 1, "carrier": "Example Mobile"})

    read_count = 0
    real_read_text = Path.read_text

    def _counting_read_text(self: Path, *args, **kwargs):
        nonlocal read_count
        if self == store.path:
            read_count += 1
        return real_read_text(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", _counting_read_text)

    first = store.load()
    second = store.load()
    assert read_count == 1
    assert first == {"cell": {"tier": 1, "carrier": "Example Mobile"}}
    assert second == {"cell": {"tier": 1, "carrier": "Example Mobile"}}

    # Mutating returned dicts must not corrupt the cached data.
    first["cell"]["tier"] = 99
    first["injected"] = {"tier": 5}
    third = store.load()
    assert read_count == 1
    assert third == {"cell": {"tier": 1, "carrier": "Example Mobile"}}


def test_leg_store_load_invalidates_on_save_external_edit_delete_and_error(tmp_path, caplog):
    """LegStore.load() reloads on save or external file edit, clears on delete, logs on corrupt."""
    store = LegStore(tmp_path)
    store.update("cell", {"tier": 1})
    assert store.load() == {"cell": {"tier": 1}}

    # Invalidation via save/update.
    store.save({"cell": {"tier": 2}})
    assert store.load() == {"cell": {"tier": 2}}

    # Invalidation via external write (different size and bumped mtime).
    store.path.write_text(
        json.dumps({"version": 1, "legs": {"cell": {"tier": 3, "carrier": "Updated"}}}),
        encoding="utf-8",
    )
    st = store.path.stat()
    os.utime(store.path, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000))
    assert store.load() == {"cell": {"tier": 3, "carrier": "Updated"}}

    # File deleted -> cache cleared, returns {}.
    store.path.unlink()
    assert store.load() == {}

    # Corrupt file -> logs error on every load and returns {}.
    store.path.write_text("{not-json", encoding="utf-8")
    with caplog.at_level(logging.ERROR, logger="zippie.store"):
        assert store.load() == {}
        assert store.load() == {}
    assert caplog.text.count("legs.json unreadable") == 2
