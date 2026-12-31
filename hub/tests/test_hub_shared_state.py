"""Tests for zippie-hub HA shared state store, epoch-fenced poller lease, and manifests."""

from __future__ import annotations

import json
import shutil
import threading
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


def _entry(tag: str, clock: _Clock) -> dict:
    return {
        "status": _status_doc(tag),
        "at": clock(),
        "reachable": True,
        "config_error": None,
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

    assert store_a.write_router_state(epoch_a, "travel-router", _entry("a-1", clock))

    # Holder A stalls longer than the 15s lease TTL.
    clock.advance(16.0)

    # Holder B takes over at epoch 2 and writes its snapshot.
    epoch_b = store_b.try_acquire_or_renew()
    assert epoch_b == 2
    assert store_b.write_router_state(epoch_b, "travel-router", _entry("b-2", clock))

    # Stalled Holder A wakes up and attempts to write under stale epoch 1 -> refused!
    clock.advance(1.0)
    wrote = store_a.write_router_state(
        epoch_a, "travel-router", _entry("a-stale", clock)
    )
    assert wrote is False

    # Both readers see only Holder B's epoch-2 snapshot.
    assert store_a.read_router_state("travel-router")["status"]["tag"] == "b-2"
    assert store_b.read_router_state("travel-router")["status"]["tag"] == "b-2"


def test_container_restart_same_pod_name_does_not_freeze_page(tmp_path: Path) -> None:
    """A restarted container in the same pod gets a new holder id and epoch, never losing to old seq."""
    clock = _Clock(1000.0)
    store_old = hub.SharedStateStore(
        tmp_path, holder="pod-a", lease_ttl_s=15.0, clock=clock
    )
    ep1 = store_old.try_acquire_or_renew()
    assert ep1 == 1
    for i in range(400):
        assert store_old.write_router_state(
            ep1, "travel-router", _entry(f"old-{i}", clock)
        )
        clock.advance(5.0)
        assert store_old.try_acquire_or_renew() == ep1

    # Container restarts inside the same pod (same pod name "pod-a").
    store_new = hub.SharedStateStore(
        tmp_path, holder="pod-a", lease_ttl_s=15.0, clock=clock
    )
    # Must NOT renew the dead container's epoch 1 while TTL is still active.
    assert store_new.try_acquire_or_renew() is None

    # Once TTL expires, the new container takes epoch 2 and its writes win immediately.
    ep2 = None
    for i in range(50):
        clock.advance(5.0)
        ep = store_new.try_acquire_or_renew()
        if ep is not None:
            ep2 = ep
            assert store_new.write_router_state(
                ep2, "travel-router", _entry(f"new-{i}", clock)
            )

    assert ep2 == 2
    latest = store_new.read_router_state("travel-router")
    assert latest is not None
    assert latest["status"]["tag"] == "new-49"
    assert latest["at"] == clock()


def test_lease_renewal_stall_never_overwrites_newer_epoch_or_reuses_epoch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """If holder A stalls mid-lease-write and B takes epoch 2, B keeps epoch 2 and A never takes epoch 2."""
    clock = _Clock(1000.0)
    store_a = hub.SharedStateStore(
        tmp_path, holder="pod-a", lease_ttl_s=15.0, clock=clock
    )
    store_b = hub.SharedStateStore(
        tmp_path, holder="pod-b", lease_ttl_s=15.0, clock=clock
    )
    assert store_a.try_acquire_or_renew() == 1

    orig_write = hub._atomic_write_json
    state = {"triggered": False, "epoch_b": None}

    def stalled_lease_write(path: Path, payload: dict) -> None:
        if (
            not state["triggered"]
            and path.name.endswith(".lease.json")
            and payload.get("holder") == store_a.holder_id
        ):
            state["triggered"] = True
            clock.advance(31.0)
            state["epoch_b"] = store_b.try_acquire_or_renew()
            for i in range(5):
                assert store_b.write_router_state(
                    state["epoch_b"], "travel-router", _entry(f"b-{i}", clock)
                )
        orig_write(path, payload)

    monkeypatch.setattr(hub, "_atomic_write_json", stalled_lease_write)

    # A's stalled renewal must NOT succeed once B has claimed epoch 2.
    res_a = store_a.try_acquire_or_renew()
    assert state["epoch_b"] == 2
    assert res_a is None
    assert store_b.holds_epoch(2) is True

    # While B's epoch 2 is live, A cannot take over.
    assert store_a.try_acquire_or_renew() is None

    # After B's epoch 2 expires, A must advance to epoch 3 (never reusing epoch 2).
    clock.advance(20.0)
    ep_a_next = store_a.try_acquire_or_renew()
    assert ep_a_next == 3
    assert store_a.write_router_state(
        ep_a_next, "travel-router", _entry("a-epoch-3", clock)
    )
    assert store_b.read_router_state("travel-router")["status"]["tag"] == "a-epoch-3"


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
        epoch_b, "travel-router", _entry("b-epoch-2", clock)
    )

    # Simulate TOCTOU: stale epoch-1 file materializes on the share AFTER epoch-2 was committed.
    routers_dir = tmp_path / "routers"
    stale_file = routers_dir / "travel-router-000000000001-000000000099.json"
    stale_file.write_text(
        json.dumps(
            {
                "epoch": 1,
                "seq": 99,
                "holder": store_a.holder_id,
                "entry": _entry("a-late-toctou", clock),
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
    assert store.write_router_state(epoch, "travel-router", _entry("good-v1", clock))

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
                "holder": store.holder_id,
                "entry": _entry("uncommitted-tmp", clock),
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


def test_two_registries_share_router_state_clients_and_failover(
    tmp_path: Path,
) -> None:
    """Standby replica serves leader's router status and client pushes via background sync, and takes over on failure."""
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
    assert reg_a.note_router(
        "travel-router", _status_doc("live-1"), reachable=True, lease_epoch=epoch_a
    )
    assert reg_a.note_client(
        "iphone", {"name": "iphone", "label": "iPhone", "legs": []}
    )
    # Background sync flushes dirty client from A and pulls state into B.
    reg_a.sync_from_store()
    reg_b.sync_from_store()

    status_b, at_b, reachable_b, err_b = reg_b.router_sample("travel-router")
    assert status_b is not None and status_b["tag"] == "live-1"
    assert reachable_b is True and err_b is None and at_b is not None
    node_names = {n["name"] for n in reg_b.snapshot()}
    assert {"travel-router", "iphone"} <= node_names

    # Leader A dies (stops renewing); after TTL, pod B takes over and publishes new status.
    clock.advance(12.0)
    epoch_b = store_b.try_acquire_or_renew()
    assert epoch_b == 2
    assert reg_b.note_router(
        "travel-router",
        _status_doc("live-2-from-b"),
        reachable=True,
        lease_epoch=epoch_b,
    )
    reg_a.sync_from_store()
    status_a, _, _, _ = reg_a.router_sample("travel-router")
    assert status_a is not None and status_a["tag"] == "live-2-from-b"


def test_standby_preserves_history_and_ignores_stale_sync(tmp_path: Path) -> None:
    """Interleaved router_sample() never drops history samples, and older (epoch, seq) never regresses memory."""
    clock = _Clock(4500.0)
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

    observed: list[str] = []
    orig_observe = reg_b._history["router", "travel-router"].observe

    def spy_observe(status: dict, now: float, **kwargs) -> None:
        observed.append(status["tag"])
        orig_observe(status, now, **kwargs)

    reg_b._history["router", "travel-router"].observe = spy_observe

    ep = store_a.try_acquire_or_renew()
    assert ep == 1
    for i in range(6):
        clock.advance(2.0)
        reg_a.note_router(
            "travel-router", _status_doc(f"s-{i}"), reachable=True, lease_epoch=ep
        )
        if i % 2:
            reg_b.router_sample("travel-router")
        reg_b.sync_from_store()

    assert observed == [f"s-{i}" for i in range(6)]


def test_share_unavailable_degrades_gracefully_and_keeps_serving(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """When the share disappears, startup does not crash, /readyz stays 200, and pods poll locally in memory."""
    state_dir = tmp_path / "share"
    state_dir.mkdir()
    clock = _Clock(6000.0)
    routers = [
        {
            "name": "travel-router",
            "label": "Travel router",
            "status_url": "http://127.0.0.1:1/api/status",
        }
    ]
    store = hub.SharedStateStore(
        state_dir, holder="pod-a", lease_ttl_s=15.0, clock=clock
    )
    reg = hub.Registry(routers, state_store=store)
    ep = store.try_acquire_or_renew()
    assert ep == 1

    # Take the share away (replace directory with a regular file so every dir op fails with OSError).
    shutil.rmtree(state_dir)
    state_dir.write_text("not-a-dir")

    # Startup against a broken share must not raise or block on I/O.
    store_restart = hub.SharedStateStore(
        state_dir, holder="pod-b", lease_ttl_s=15.0, clock=clock
    )
    assert store_restart.try_acquire_or_renew() is None
    assert store_restart.available is False

    # Lease acquisition reports share unavailable, and poll fallback keeps fresh polls in memory.
    assert store.try_acquire_or_renew() is None
    assert store.available is False
    assert reg.note_router(
        "travel-router",
        _status_doc("local-fallback"),
        reachable=True,
        lease_epoch=ep,
    )
    status, _, reachable, _ = reg.router_sample("travel-router")
    assert status is not None and status["tag"] == "local-fallback"
    assert reachable is True

    # /readyz stays 200 (share is not a SPOF), and /api/nodes answers from memory with sharedStateDegraded=True.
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
        with urllib.request.urlopen(
            f"http://127.0.0.1:{port}/api/nodes", timeout=3
        ) as resp:
            assert resp.status == 200
            doc = json.loads(resp.read())
            assert doc["sharedStateDegraded"] is True
            assert doc["nodes"][0]["name"] == "travel-router"
            assert doc["nodes"][0]["unreachable"] is False
    finally:
        srv.shutdown()
        srv.server_close()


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
    reg_a.sync_from_store()
    status_a, _, _, _ = reg_a.router_sample("travel-router")
    assert status_a is not None and status_a["tag"] == "from-b-epoch-2"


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
    node_selector = pod_spec.get("nodeSelector") or {}
    assert "zippie.dev/home-exit" not in node_selector
    assert node_selector.get("zippie.dev/shared-storage") == "true"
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


def test_hanging_share_does_not_block_startup_or_poller(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A share whose I/O hangs (like NFS timeo) must not block startup or stop poll_routers."""
    monkeypatch.setattr(hub, "POLL_INTERVAL_S", 0.1)
    # 1. Startup must not block even if directory creation on the share stalls.
    stalled = threading.Event()
    orig_ensure = hub.SharedStateStore._ensure_dirs

    def blocking_ensure(self):
        stalled.wait(timeout=5.0)
        return orig_ensure(self)

    monkeypatch.setattr(hub.SharedStateStore, "_ensure_dirs", blocking_ensure)
    import time as _time

    start = _time.monotonic()
    store_init = hub.SharedStateStore(tmp_path, holder="startup-check")
    elapsed = _time.monotonic() - start
    stalled.set()
    assert elapsed < 0.5
    assert store_init is not None
    monkeypatch.setattr(hub.SharedStateStore, "_ensure_dirs", orig_ensure)

    # 2. Live poller must keep polling locally and report degraded when the share hangs.
    polls: list[float] = []
    monkeypatch.setattr(
        hub,
        "fetch_router_status",
        lambda n, u: (polls.append(_time.monotonic()), (_status_doc("ok"), True))[1],
    )
    routers = [
        {
            "name": "travel-router",
            "label": "Travel router",
            "status_url": "http://127.0.0.1:1/api/status",
        }
    ]
    store = hub.SharedStateStore(tmp_path / "live", holder="pod-a")
    reg = hub.Registry(routers, state_store=store)
    stop = threading.Event()
    hang = threading.Event()
    release = threading.Event()

    orig_highest = store._highest_epoch

    def hanging_highest() -> int:
        if hang.is_set():
            release.wait(timeout=5.0)
        return orig_highest()

    monkeypatch.setattr(store, "_highest_epoch", hanging_highest)
    poller = threading.Thread(
        target=hub.poll_routers,
        args=(reg, routers, stop, hub.PathHealthLog()),
        daemon=True,
    )
    poller.start()
    try:
        _time.sleep(0.5)
        before = len(polls)
        assert before >= 2
        assert reg.shared_state_degraded() is False

        hang.set()
        _time.sleep(0.5)
        mid = len(polls)
        _time.sleep(0.8)
        during_hang = len(polls) - mid
        assert during_hang >= 3, f"poller stalled during share hang: {during_hang}"
        assert reg.shared_state_degraded() is True
    finally:
        release.set()
        stop.set()
        poller.join(timeout=2.0)
