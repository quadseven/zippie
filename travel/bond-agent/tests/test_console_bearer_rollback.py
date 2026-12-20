"""Console bearer-token rollback during certificate migration (#344).

An authenticated local operator can enable bearer-token acceptance after the
certificate migration is complete, and an unauthenticated request cannot. The
rollback is bounded by a TTL and is visible on /api/status while enabled,
including across a restart.
"""

from __future__ import annotations

import json
import threading
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

import pytest

from zippie import console
from zippie.agent import BondAgent
from zippie.bearer_rollback import BearerRollback, MAX_TTL_S
from zippie.config import parse_config
from zippie.dynamic import DynamicLegs
from zippie.pairing import PairingRequests

# Documentation-range address used in these HTTP tests. The console's normal
# LAN-address check is patched below because the test server runs on loopback.
PHONE_HOST = "192.0.2.2"
# A name long enough to pass the leg name validator (2-32 chars).
LEG_NAME = "phone-1"


@pytest.fixture(autouse=True)
def allow_documentation_host_for_tests(monkeypatch):
    """Treat the documentation address as a LAN host in console integration tests."""
    from zippie import dynamic

    is_private_v4 = dynamic.is_private_v4
    monkeypatch.setattr(
        dynamic,
        "is_private_v4",
        lambda host: host == PHONE_HOST or is_private_v4(host),
    )


def _agent(tmp_path):
    return BondAgent(
        parse_config(
            {
                "agent": {
                    "private_key": "cGtleQ==",
                    "state_dir": str(tmp_path),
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
                "paths": [{"name": "att", "interface": "eth0", "tier": 1}],
            }
        )
    )


def _call(base, method, path, body=None, token=None):
    data = (
        None if body is None else (body if isinstance(body, bytes) else json.dumps(body).encode())
    )
    req = urllib.request.Request(base + path, data=data, method=method)  # noqa: S310
    req.add_header("Content-Type", "application/json")
    if token is not None:
        req.add_header("Authorization", f"Bearer {token}")
    try:
        with urllib.request.urlopen(req, timeout=5) as r:  # noqa: S310
            return r.status, json.loads(r.read() or b"null")
    except urllib.error.HTTPError as exc:
        raw = exc.read()
        try:
            return exc.code, json.loads(raw)
        except ValueError:
            return exc.code, None


@pytest.fixture
def served(tmp_path):
    agent = _agent(tmp_path)
    agent.start_dashboard()
    yield agent, f"http://127.0.0.1:{agent._http.server_address[1]}"
    agent.stop_dashboard()


# ---- the seam: the same handler against a fake, with no BondAgent ----------


class FakeSeam:
    """The whole of what the console may ask of the agent."""

    def __init__(self, state_dir: Path) -> None:
        self.dynamic = DynamicLegs()
        self.pairing = PairingRequests()
        self.bearer_rollback = BearerRollback(state_dir)
        self.writes: list[tuple[str, dict]] = []
        self.rollback_calls: list[tuple[bool, float]] = []

    def console_token(self) -> str:
        return "fake-token"

    def status_dict(self) -> dict:
        return {"fake": True}

    def set_leg_fields(self, name: str, fields: dict) -> dict:
        if name != "known":
            raise KeyError(name)
        self.writes.append((name, fields))
        return dict(fields)

    def series_payload(self, since=None):
        return {"points": [], "count": 0}

    def discovery_roster(self):
        return []


@pytest.fixture
def fake(tmp_path):
    seam = FakeSeam(tmp_path)
    server = ThreadingHTTPServer(("127.0.0.1", 0), console.make_handler(seam))
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield seam, f"http://127.0.0.1:{server.server_address[1]}"
    server.shutdown()
    server.server_close()


# ---- rollback state is persisted and visible --------------------------------


def test_rollback_defaults_to_disabled(fake):
    seam, _ = fake
    assert not seam.bearer_rollback.is_enabled()


def test_rollback_enable_persists_across_instances(tmp_path):
    first = BearerRollback(tmp_path, clock=lambda: 1000.0)
    first.enable(ttl_s=3600)
    second = BearerRollback(tmp_path, clock=lambda: 1000.0)
    assert second.is_enabled()
    assert second.state()["enabled"] is True


def test_rollback_expires_after_ttl(tmp_path):
    now = 1000.0
    first = BearerRollback(tmp_path, clock=lambda: now)
    first.enable(ttl_s=60)
    assert first.is_enabled()
    after = BearerRollback(tmp_path, clock=lambda: now + 61)
    assert not after.is_enabled()


# ---- migration completion gate ---------------------------------------------


def test_bearer_accepted_when_migration_not_complete(fake):
    """No device records configured: bearer tokens work as before."""
    seam, base = fake
    status, _ = _call(
        base,
        "POST",
        "/api/legs/announce",
        {"name": LEG_NAME, "host": PHONE_HOST, "port": 51999},
        token=seam.console_token(),
    )
    assert status == 200


def _fake_with_records(tmp_path, records_path):
    """Fake seam whose handler has device_records set. Runs over plain HTTP;
    no TLS, so no client certificate is ever presented and _device_id is not
    reached - only _migration_in_progress reads the records file."""
    seam = FakeSeam(tmp_path)
    server = ThreadingHTTPServer(
        ("127.0.0.1", 0),
        console.make_handler(seam, device_records=str(records_path)),
    )
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{server.server_address[1]}"
    return seam, base, server


def test_bearer_refused_when_migration_complete_and_no_rollback(tmp_path):
    """Device records, all migrated, no rollback: bearer token is refused."""
    records = tmp_path / "devices.json"
    records.write_text(
        json.dumps(
            {
                "version": 1,
                "devices": [
                    {
                        "device_id": "phone-a",
                        "fingerprint_sha256": "0" * 64,
                        "status": "active",
                        "migration_status": "migrated",
                    }
                ],
            }
        )
    )
    seam, base, server = _fake_with_records(tmp_path, records)
    try:
        status, body = _call(
            base,
            "POST",
            "/api/legs/announce",
            {"name": LEG_NAME, "host": PHONE_HOST, "port": 51999},
            token=seam.console_token(),
        )
        assert status == 401, f"expected 401, got {status}: {body}"
        assert "refused" in body["error"]
    finally:
        server.shutdown()
        server.server_close()


def test_bearer_accepted_when_migration_complete_and_rollback_enabled(tmp_path):
    """Device records, all migrated, rollback enabled: bearer token works."""
    records = tmp_path / "devices.json"
    records.write_text(
        json.dumps(
            {
                "version": 1,
                "devices": [
                    {
                        "device_id": "phone-a",
                        "fingerprint_sha256": "0" * 64,
                        "status": "active",
                        "migration_status": "migrated",
                    }
                ],
            }
        )
    )
    seam, base, server = _fake_with_records(tmp_path, records)
    seam.bearer_rollback.enable(ttl_s=3600)
    try:
        status, _ = _call(
            base,
            "POST",
            "/api/legs/announce",
            {"name": LEG_NAME, "host": PHONE_HOST, "port": 51999},
            token=seam.console_token(),
        )
        assert status == 200, f"expected 200, got {status}"
    finally:
        server.shutdown()
        server.server_close()


def test_unmigrated_device_means_bearer_still_accepted(tmp_path):
    """Device records with a not_migrated device: bearer tokens still work."""
    records = tmp_path / "devices.json"
    records.write_text(
        json.dumps(
            {
                "version": 1,
                "devices": [
                    {
                        "device_id": "phone-b",
                        "fingerprint_sha256": "1" * 64,
                        "status": "active",
                        "migration_status": "migrated",
                    },
                    {
                        "device_id": "phone-a",
                        "fingerprint_sha256": "0" * 64,
                        "status": "active",
                        "migration_status": "not_migrated",
                    },
                ],
            }
        )
    )
    seam, base, server = _fake_with_records(tmp_path, records)
    try:
        status, _ = _call(
            base,
            "POST",
            "/api/legs/announce",
            {"name": LEG_NAME, "host": PHONE_HOST, "port": 51999},
            token=seam.console_token(),
        )
        assert status == 200, f"expected 200, got {status}"
    finally:
        server.shutdown()
        server.server_close()


def test_empty_device_records_means_bearer_still_accepted(tmp_path):
    """Device records with no devices: migration not complete, bearer works."""
    records = tmp_path / "devices.json"
    records.write_text(json.dumps({"version": 1, "devices": []}))
    seam, base, server = _fake_with_records(tmp_path, records)
    try:
        status, _ = _call(
            base,
            "POST",
            "/api/legs/announce",
            {"name": LEG_NAME, "host": PHONE_HOST, "port": 51999},
            token=seam.console_token(),
        )
        assert status == 200, f"expected 200, got {status}"
    finally:
        server.shutdown()
        server.server_close()


@pytest.mark.parametrize(
    "snapshot",
    [None, "{", '{"version":1,"devices":[null]}', '{"version":1,"devices":[{}]}'],
)
def test_unreadable_records_refuse_bearer_and_warn(tmp_path, caplog, snapshot):
    records = tmp_path / "devices.json"
    if snapshot is not None:
        records.write_text(snapshot)
    seam, base, server = _fake_with_records(tmp_path, records)
    try:
        status, _ = _call(
            base,
            "POST",
            "/api/legs/announce",
            {"name": LEG_NAME, "host": PHONE_HOST, "port": 51999},
            token=seam.console_token(),
        )
        assert status == 401
        assert any(
            "migration records" in message and str(records) in message
            for message in caplog.messages
        )
    finally:
        server.shutdown()
        server.server_close()


# ---- rollback control route -------------------------------------------------


def test_unauthenticated_request_cannot_enable_rollback(fake):
    seam, base = fake
    status, _ = _call(
        base,
        "POST",
        "/api/console/bearer-rollback",
        {"enable": True, "ttl_s": 3600},
    )
    assert status == 401
    assert not seam.bearer_rollback.is_enabled()


def test_authenticated_operator_can_enable_rollback(fake):
    seam, base = fake
    status, body = _call(
        base,
        "POST",
        "/api/console/bearer-rollback",
        {"enable": True, "ttl_s": 3600},
        token=seam.console_token(),
    )
    assert status == 200, f"expected 200, got {status}: {body}"
    assert body["enabled"] is True
    assert seam.bearer_rollback.is_enabled()


def test_authenticated_operator_can_enable_rollback_after_migration_complete(tmp_path):
    records = tmp_path / "devices.json"
    records.write_text(
        json.dumps(
            {
                "version": 1,
                "devices": [
                    {
                        "device_id": "phone-a",
                        "fingerprint_sha256": "0" * 64,
                        "status": "active",
                        "migration_status": "migrated",
                    }
                ],
            }
        )
    )
    seam, base, server = _fake_with_records(tmp_path, records)
    try:
        status, body = _call(
            base,
            "POST",
            "/api/console/bearer-rollback",
            {"enable": True, "ttl_s": 3600},
            token=seam.console_token(),
        )
        assert status == 200, f"expected 200, got {status}: {body}"
        assert seam.bearer_rollback.is_enabled()
    finally:
        server.shutdown()
        server.server_close()


def test_authenticated_operator_can_disable_rollback(fake):
    seam, base = fake
    seam.bearer_rollback.enable(ttl_s=3600)
    assert seam.bearer_rollback.is_enabled()
    status, body = _call(
        base,
        "POST",
        "/api/console/bearer-rollback",
        {"enable": False},
        token=seam.console_token(),
    )
    assert status == 200
    assert body["enabled"] is False
    assert not seam.bearer_rollback.is_enabled()


@pytest.mark.parametrize(
    ("payload", "was_enabled"),
    [
        (b'{"enable": true, "ttl_s": "forever"}', False),
        (b'{"enable": true, "ttl_s": null}', False),
        (b'{"enable": true, "ttl_s": 1e999}', False),
        (b'{"enable": true, "ttl_s": "nan"}', False),
        (b'{"enable": true, "ttl_s": true}', False),
        (f'{{"enable": true, "ttl_s": {MAX_TTL_S + 1}}}'.encode(), False),
        (b'{"enable": true, "ttl_s": 0}', False),
        (b'{"enable": true, "ttl_s": -1}', False),
        (b'{"enable": "false"}', False),
        (b'{"enable": 1}', False),
        (b"{}", True),
    ],
)
def test_invalid_rollback_request_preserves_state(fake, payload, was_enabled):
    seam, base = fake
    if was_enabled:
        seam.bearer_rollback.enable()
    status, _ = _call(
        base, "POST", "/api/console/bearer-rollback", payload, token=seam.console_token()
    )
    assert status == 400
    assert seam.bearer_rollback.is_enabled() is was_enabled


def test_wrong_token_cannot_enable_rollback(fake):
    seam, base = fake
    status, _ = _call(
        base,
        "POST",
        "/api/console/bearer-rollback",
        {"enable": True, "ttl_s": 3600},
        token=seam.console_token() + "-wrong",
    )
    assert status == 401
    assert not seam.bearer_rollback.is_enabled()


# ---- bearer auth during rollback -------------------------------------------


def test_agent_accepts_bearer_during_rollback(served):
    agent, base = served
    agent.bearer_rollback.enable(ttl_s=3600)
    status, _ = _call(
        base,
        "POST",
        "/api/legs/announce",
        {"name": LEG_NAME, "host": PHONE_HOST, "port": 51999},
        token=agent.console_token(),
    )
    assert status == 200


# ---- rollback is visible on status ------------------------------------------


def test_rollback_state_in_status_document(served):
    agent, base = served
    control = "/api/console/bearer-rollback"
    token = agent.console_token()
    agent._publish_status(agent.status_dict())
    assert _call(base, "GET", "/api/status")[1]["bearer_rollback"]["enabled"] is False
    assert _call(base, "POST", control, {"enable": True}, token=token)[0] == 200
    status, body = _call(base, "GET", "/api/status")
    assert status == 200
    br = body.get("bearer_rollback")
    assert br is not None
    assert br["enabled"] is True
    assert br["expires_at"] is not None
    assert br["expired"] is False
    agent._publish_status(body)
    assert _call(base, "POST", control, {"enable": False}, token=token)[0] == 200
    assert _call(base, "GET", "/api/status")[1]["bearer_rollback"]["enabled"] is False


def test_status_warns_on_corrupt_rollback_state_but_not_first_boot(served, caplog):
    agent, base = served
    path = agent.bearer_rollback.path
    assert _call(base, "GET", "/api/status")[1]["bearer_rollback"]["enabled"] is False
    assert str(path) not in caplog.text
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("{", encoding="utf-8")
    assert _call(base, "GET", "/api/status")[1]["bearer_rollback"]["enabled"] is False
    assert str(path) in caplog.text
