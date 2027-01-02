"""Concurrency, read-deduplication, and cache tests for status snapshots and LegStore."""

from __future__ import annotations

import json
import logging
import os
import threading
import time
from pathlib import Path
from types import SimpleNamespace

from zippie import agent as agent_mod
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


def test_uptime_ignores_a_step_of_the_wall_clock(tmp_path, monkeypatch):
    """A router without a battery clock boots at its last saved time, then jumps.

    Seen on a travel router: 210 s into a new run the agent reported 34,948 s,
    so the restart read as one long run of the old agent.
    """
    wall = {"now": 1_798_866_719.0}
    mono = {"now": 40.0}
    clock = {**vars(time), "time": lambda: wall["now"], "monotonic": lambda: mono["now"]}
    monkeypatch.setattr(agent_mod, "time", SimpleNamespace(**clock))
    monkeypatch.setattr(net, "wan_gateways", dict)
    monkeypatch.setattr(net, "wg_peer_endpoint", lambda iface: None)
    agent = _make_agent(tmp_path)

    mono["now"] += 210.0
    wall["now"] += 34_948.0

    assert agent.status_dict()["uptime_s"] == 210.0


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

    parse_count = 0
    real_json_load = json.load

    def _counting_json_load(fp, *args, **kwargs):
        nonlocal parse_count
        parse_count += 1
        return real_json_load(fp, *args, **kwargs)

    monkeypatch.setattr(json, "load", _counting_json_load)

    first = store.load()
    second = store.load()
    assert parse_count == 1
    assert first == {"cell": {"tier": 1, "carrier": "Example Mobile"}}
    assert second == {"cell": {"tier": 1, "carrier": "Example Mobile"}}

    # Mutating returned dicts must not corrupt the cached data.
    first["cell"]["tier"] = 99
    first["injected"] = {"tier": 5}
    third = store.load()
    assert parse_count == 1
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


def test_status_response_cold_start_falls_back_to_live_status_dict(tmp_path, monkeypatch):
    """Before loop_once() publishes a tick, status_response() falls back to live status_dict()."""
    agent = _make_agent(tmp_path)
    calls = 0

    def _live_status():
        nonlocal calls
        calls += 1
        return {"version": "cold-start", "calls": calls}

    monkeypatch.setattr(agent, "status_dict", _live_status)

    body, enc = agent.status_response(None)
    assert enc is None
    assert json.loads(body) == {"version": "cold-start", "calls": 1}
    assert calls == 1


def test_status_response_caches_tick_lazily_without_holding_agent_lock(tmp_path, monkeypatch):
    """loop_once() publishes unencoded status; first plain/gzip polls encode lazily outside _lock."""
    import gzip

    from zippie import console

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
    agent.telemetry = SimpleNamespace(emit_status=lambda _doc: None)

    large_doc = {
        "version": "cached-tick",
        "legs": [{"name": f"leg-{i}", "detail": "x" * 64} for i in range(25)],
    }
    status_calls = 0

    def _counting_status():
        nonlocal status_calls
        status_calls += 1
        return large_doc

    monkeypatch.setattr(agent, "status_dict", _counting_status)

    agent.loop_once()
    assert status_calls == 1
    assert agent._published_status is not None
    assert agent._published_status[2] is None
    assert agent._published_status[3] is None

    # Hold agent._lock while polling status_response() to prove serialization and
    # gzip compression never acquire BondAgent._lock.
    with agent._lock:
        plain_body, plain_enc = agent.status_response(None)
        assert plain_enc is None
        assert json.loads(plain_body) == large_doc
        assert agent._published_status[2] == plain_body
        assert agent._published_status[3] is None

        gz_body, gz_enc = agent.status_response("gzip, deflate")
        assert gz_enc == "gzip"
        assert json.loads(gzip.decompress(gz_body)) == large_doc
        assert agent._published_status[3] == gz_body

        # Subsequent polls hit the cached bytes directly with zero status_dict() calls.
        assert agent.status_response(None) == (plain_body, None)
        assert agent.status_response("gzip") == (gz_body, "gzip")

    assert status_calls == 1
    assert gz_body == gzip.compress(plain_body, compresslevel=console.GZIP_COMPRESS_LEVEL, mtime=0)


def test_status_response_ttl_expiry_falls_back_to_live_status_dict(tmp_path, monkeypatch):
    """Once the published tick ages past max(2.0, probe_interval_s * 2), fall back live."""
    from zippie import agent as agent_mod

    agent = _make_agent(tmp_path)
    clock = [100.0]
    monkeypatch.setattr(agent_mod.time, "monotonic", lambda: clock[0])

    live_calls = 0

    def _live_status():
        nonlocal live_calls
        live_calls += 1
        return {"source": "live", "calls": live_calls}

    monkeypatch.setattr(agent, "status_dict", _live_status)
    agent._publish_status({"source": "cached"})

    ttl_s = max(2.0, (agent.config.policy.probe_interval_ms / 1000.0) * 2.0)
    clock[0] = 100.0 + ttl_s
    body, enc = agent.status_response(None)
    assert enc is None
    assert json.loads(body) == {"source": "cached"}
    assert live_calls == 0

    clock[0] = 100.0 + ttl_s + 0.01
    body_expired, enc_expired = agent.status_response(None)
    assert enc_expired is None
    assert json.loads(body_expired) == {"source": "live", "calls": 1}
    assert live_calls == 1


def test_agent_mutations_invalidate_status_cache(tmp_path, monkeypatch):
    """set_leg_fields, apply_policy, apply_leg_overrides, reconcile_dynamic_legs clear cache."""
    agent = _make_agent(tmp_path)
    monkeypatch.setattr(agent, "_resolve_home_ip", lambda: None)
    monkeypatch.setattr(agent, "_install_default_route", lambda *_a, **_kw: False)
    monkeypatch.setattr(net, "ensure_firewall", lambda *_a, **_kw: None)

    agent._publish_status({"marker": 1})
    assert agent._published_status is not None
    agent.set_leg_fields("cell", {"tier": 2})
    assert agent._published_status is None

    agent._publish_status({"marker": 2})
    agent.apply_policy()
    assert agent._published_status is None

    agent._publish_status({"marker": 3})
    agent.apply_leg_overrides()
    assert agent._published_status is None

    agent._publish_status({"marker": 4})
    agent.reconcile_dynamic_legs()
    assert agent._published_status is None
