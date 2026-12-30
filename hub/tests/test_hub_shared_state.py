"""Tests for zippie-hub HA shared state store, epoch-fenced poller lease, and manifests."""

from __future__ import annotations

import json
import os
import threading
import urllib.error
import urllib.request
from pathlib import Path

import pytest
import yaml

import hub

REPO = Path(__file__).resolve().parents[2]
HUB_DEPLOY_DIR = REPO / "deploy" / "oke" / "zippie-hub"


class _Clock:
    def __init__(self, t: float = 1000.0) -> None:
        self.t = t

    def __call__(self) -> float:
        return self.t

    def advance(self, dt: float) -> None:
        self.t += dt


def _status_doc(tag: str) -> dict:
    return {
        "router": "travel-router",
        "tag": tag,
        "legs": [{"name": "ethernet", "state": "up", "rtt_ms": 12}],
    }


def test_stalled_poller_cannot_write_after_lease_expires_and_takeover(
    tmp_path: Path,
) -> None:
    """Two pollers never both write when the holder stalls past the lease TTL and wakes up."""
    clock = _Clock(1000.0)
    store_a = hub.SharedStateStore(
        tmp_path, holder="pod-a", lease_ttl_s=15.0, clock=clock
    )
    store_b = hub.SharedStateStore(
        tmp_path, holder="pod-b", lease_ttl_s=15.0, clock=clock
    )

    epoch_a = store_a.try_acquire_or_renew()
    assert epoch_a == 1
    assert store_b.try_acquire_or_renew() is None

    assert store_a.write_router_state(
        epoch_a,
        "travel-router",
        {
            "status": _status_doc("a-1"),
            "at": clock(),
            "reachable": True,
            "config_error": None,
        },
    )

    # Holder A stalls longer than the 15s lease TTL.
    clock.advance(16.0)

    # Holder B takes over at epoch 2 and writes its snapshot.
    epoch_b = store_b.try_acquire_or_renew()
    assert epoch_b == 2
    assert store_b.write_router_state(
        epoch_b,
        "travel-router",
        {
            "status": _status_doc("b-2"),
            "at": clock(),
            "reachable": True,
            "config_error": None,
        },
    )

    # Stalled Holder A wakes up and attempts to write under stale epoch 1 -> refused!
    clock.advance(1.0)
    wrote = store_a.write_router_state(
        epoch_a,
        "travel-router",
        {
            "status": _status_doc("a-stale"),
            "at": clock(),
            "reachable": True,
            "config_error": None,
        },
    )
    assert wrote is False

    # Both readers see only Holder B's epoch-2 snapshot.
    assert store_a.read_router_state("travel-router")["status"]["tag"] == "b-2"
    assert store_b.read_router_state("travel-router")["status"]["tag"] == "b-2"


def test_late_epoch_file_never_overrides_newer_epoch(tmp_path: Path) -> None:
    """Even if a stalled holder's epoch-1 file lands on disk after epoch-2, readers pick epoch 2."""
    clock = _Clock(2000.0)
    store_a = hub.SharedStateStore(
        tmp_path, holder="pod-a", lease_ttl_s=15.0, clock=clock
    )
    store_b = hub.SharedStateStore(
        tmp_path, holder="pod-b", lease_ttl_s=15.0, clock=clock
    )

    epoch_a = store_a.try_acquire_or_renew()
    assert epoch_a == 1
    clock.advance(20.0)
    epoch_b = store_b.try_acquire_or_renew()
    assert epoch_b == 2
    assert store_b.write_router_state(
        epoch_b,
        "travel-router",
        {
            "status": _status_doc("b-epoch-2"),
            "at": clock(),
            "reachable": True,
            "config_error": None,
        },
    )

    # Simulate TOCTOU: stale epoch-1 file materializes on the share AFTER epoch-2 was committed.
    routers_dir = tmp_path / "routers"
    stale_file = routers_dir / "travel-router-000000000001-000000000099.json"
    stale_file.write_text(
        json.dumps(
            {
                "epoch": 1,
                "seq": 99,
                "holder": "pod-a",
                "entry": {
                    "status": _status_doc("a-late-toctou"),
                    "at": clock(),
                    "reachable": True,
                    "config_error": None,
                },
            }
        )
    )

    assert store_a.read_router_state("travel-router")["status"]["tag"] == "b-epoch-2"
    assert store_b.read_router_state("travel-router")["status"]["tag"] == "b-epoch-2"


def test_half_written_and_tmp_files_are_never_read(tmp_path: Path) -> None:
    """Truncated JSON files and in-progress .tmp files are ignored; last intact snapshot wins."""
    clock = _Clock(3000.0)
    store = hub.SharedStateStore(
        tmp_path, holder="pod-a", lease_ttl_s=15.0, clock=clock
    )
    epoch = store.try_acquire_or_renew()
    assert epoch == 1
    assert store.write_router_state(
        epoch,
        "travel-router",
        {
            "status": _status_doc("good-v1"),
            "at": clock(),
            "reachable": True,
            "config_error": None,
        },
    )

    routers_dir = tmp_path / "routers"
    # Higher-epoch half-written file (truncated JSON)
    (routers_dir / "travel-router-000000000002-000000000001.json").write_text(
        '{"epoch": 2, "entry": {"status": '
    )
    # Higher-epoch in-progress .tmp file (even with valid JSON, must be ignored)
    (routers_dir / "travel-router-000000000003-000000000001.json.tmp").write_text(
        json.dumps(
            {
                "epoch": 3,
                "seq": 1,
                "holder": "pod-a",
                "entry": {
                    "status": _status_doc("uncommitted-tmp"),
                    "at": clock(),
                    "reachable": True,
                    "config_error": None,
                },
            }
        )
    )

    seen = store.read_router_state("travel-router")
    assert seen is not None
    assert seen["status"]["tag"] == "good-v1"

    # Same half-written protection for client push files.
    store.write_client(
        "iphone", {"status": {"name": "iphone"}, "at": clock(), "label": "iPhone"}
    )
    (tmp_path / "clients" / "corrupt.json").write_text('{"name": "broken"')
    (tmp_path / "clients" / "inflight.json.tmp").write_text(
        '{"name": "tmp-phone", "record": {"at": 9999}}'
    )
    clients = store.read_clients()
    assert list(clients.keys()) == ["iphone"]


def test_two_registries_share_router_state_clients_and_failover(tmp_path: Path) -> None:
    """Standby replica serves leader's router status and client pushes, and takes over on failure."""
    clock = _Clock(4000.0)
    routers = [
        {
            "name": "travel-router",
            "label": "Travel router",
            "status_url": "http://127.0.0.1:1/api/status",
        }
    ]
    store_a = hub.SharedStateStore(
        tmp_path, holder="pod-a", lease_ttl_s=10.0, clock=clock
    )
    store_b = hub.SharedStateStore(
        tmp_path, holder="pod-b", lease_ttl_s=10.0, clock=clock
    )

    reg_a = hub.Registry(routers, state_store=store_a)
    reg_b = hub.Registry(routers, state_store=store_b)

    epoch_a = store_a.try_acquire_or_renew()
    assert epoch_a == 1
    reg_a.note_router(
        "travel-router", _status_doc("live-1"), reachable=True, lease_epoch=epoch_a
    )
    assert reg_a.note_client(
        "iphone", {"name": "iphone", "label": "iPhone", "legs": []}
    )

    # Standby pod B reads router status and client push without polling the router itself.
    status_b, at_b, reachable_b, err_b = reg_b.router_sample("travel-router")
    assert status_b is not None and status_b["tag"] == "live-1"
    assert reachable_b is True and err_b is None and at_b is not None
    node_names = {n["name"] for n in reg_b.snapshot()}
    assert {"travel-router", "iphone"} <= node_names

    # Leader A dies (stops renewing); after TTL, pod B takes over and publishes new status.
    clock.advance(12.0)
    epoch_b = store_b.try_acquire_or_renew()
    assert epoch_b == 2
    reg_b.note_router(
        "travel-router",
        _status_doc("live-2-from-b"),
        reachable=True,
        lease_epoch=epoch_b,
    )
    status_a, _, _, _ = reg_a.router_sample("travel-router")
    assert status_a is not None and status_a["tag"] == "live-2-from-b"


def test_readyz_reflects_shared_state_store_health(tmp_path: Path) -> None:
    """When ZIPPIE_HUB_STATE_DIR is configured, /readyz returns 200 if healthy and 503 if wedged."""
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    store = hub.SharedStateStore(state_dir, holder="pod-a")
    routers = [
        {
            "name": "travel-router",
            "label": "Travel router",
            "status_url": "http://127.0.0.1:1/api/status",
        }
    ]
    reg = hub.Registry(routers, state_store=store)

    srv = hub._HubHTTPServer(("127.0.0.1", 0), hub.make_handler(reg, routers))
    port = srv.server_address[1]
    t = threading.Thread(
        target=srv.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True
    )
    t.start()
    try:
        with urllib.request.urlopen(
            f"http://127.0.0.1:{port}/readyz", timeout=3
        ) as resp:
            assert resp.status == 200

        # Make state_dir unreadable/unwritable (or remove it) -> /readyz must fail with 503.
        os.chmod(state_dir, 0o555)
        try:
            with pytest.raises(urllib.error.HTTPError) as exc:
                urllib.request.urlopen(f"http://127.0.0.1:{port}/readyz", timeout=3)
            assert exc.value.code == 503
        finally:
            os.chmod(state_dir, 0o755)
    finally:
        srv.shutdown()
        srv.server_close()


def test_zippie_hub_ha_manifests_contract() -> None:
    """Staged zippie-hub-ha manifests sit beside singleton zippie-hub with 2 replicas, anti-affinity, PDB, RWX PVC."""
    kust = yaml.safe_load((HUB_DEPLOY_DIR / "kustomization.yaml").read_text())
    assert "zippie-hub.yaml" in kust["resources"]
    assert "zippie-hub-ha.yaml" in kust["resources"]

    docs = list(yaml.safe_load_all((HUB_DEPLOY_DIR / "zippie-hub-ha.yaml").read_text()))
    by_kind = {d["kind"]: d for d in docs if isinstance(d, dict)}
    assert {
        "PersistentVolumeClaim",
        "Deployment",
        "Service",
        "PodDisruptionBudget",
    } <= set(by_kind)

    pvc = by_kind["PersistentVolumeClaim"]
    assert pvc["spec"]["storageClassName"] == "longhorn-replicated-rwx"
    assert "ReadWriteMany" in pvc["spec"]["accessModes"]

    dep = by_kind["Deployment"]
    assert dep["metadata"]["name"] == "zippie-hub-ha"
    assert dep["spec"]["replicas"] == 2
    assert dep["spec"]["strategy"] == {
        "type": "RollingUpdate",
        "rollingUpdate": {"maxSurge": 1, "maxUnavailable": 0},
    }
    pod_spec = dep["spec"]["template"]["spec"]
    assert "zippie.dev/home-exit" not in (pod_spec.get("nodeSelector") or {})
    anti = pod_spec["affinity"]["podAntiAffinity"][
        "requiredDuringSchedulingIgnoredDuringExecution"
    ]
    assert any(rule.get("topologyKey") == "kubernetes.io/hostname" for rule in anti)

    hub_c = next(c for c in pod_spec["containers"] if c["name"] == "hub")
    for port in hub_c.get("ports", []):
        assert "hostPort" not in port
    envs = {e["name"]: e.get("value") for e in hub_c["env"]}
    assert envs.get("ZIPPIE_HUB_STATE_DIR") == "/var/lib/zippie-hub"

    pdb = by_kind["PodDisruptionBudget"]
    assert pdb["spec"]["minAvailable"] == 1


def test_poll_cycle_fences_stalled_poller_mid_fetch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """If poller A stalls inside fetch_router_status past lease TTL, poller B takes over and A's late write is dropped."""
    clock = _Clock(5000.0)
    routers = [
        {
            "name": "travel-router",
            "label": "Travel router",
            "status_url": "http://127.0.0.1:1/api/status",
        }
    ]
    store_a = hub.SharedStateStore(
        tmp_path, holder="pod-a", lease_ttl_s=15.0, clock=clock
    )
    store_b = hub.SharedStateStore(
        tmp_path, holder="pod-b", lease_ttl_s=15.0, clock=clock
    )
    reg_a = hub.Registry(routers, state_store=store_a)
    reg_b = hub.Registry(routers, state_store=store_b)

    epoch_a = store_a.try_acquire_or_renew()
    assert epoch_a == 1

    def stalled_fetch_for_a(name: str, url: str):
        # Simulate poller A stalling for 20 s (> 15 s TTL) while fetching:
        # during the stall, poller B acquires epoch 2 and completes its poll cycle.
        clock.advance(20.0)
        epoch_b = store_b.try_acquire_or_renew()
        assert epoch_b == 2
        monkeypatch.setattr(
            hub,
            "fetch_router_status",
            lambda n, u: (_status_doc("from-b-epoch-2"), True),
        )
        hub._run_poll_cycle(
            reg_b, routers, {"travel-router": None}, hub.PathHealthLog(), None, epoch_b
        )
        return _status_doc("from-stalled-a-epoch-1"), True

    monkeypatch.setattr(hub, "fetch_router_status", stalled_fetch_for_a)
    hub._run_poll_cycle(
        reg_a, routers, {"travel-router": None}, hub.PathHealthLog(), None, epoch_a
    )

    # Stalled poller A's late write must have been fenced; both replicas see poller B's epoch-2 snapshot.
    assert (
        store_a.read_router_state("travel-router")["status"]["tag"] == "from-b-epoch-2"
    )
    assert (
        store_b.read_router_state("travel-router")["status"]["tag"] == "from-b-epoch-2"
    )
    status_a, _, _, _ = reg_a.router_sample("travel-router")
    assert status_a is not None and status_a["tag"] == "from-b-epoch-2"
