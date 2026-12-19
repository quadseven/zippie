"""Bearer-token rollback state during certificate migration (#344).

Persistent, bounded, visible: enabled state survives a restart, expires after a
TTL, and is reported on /api/status while enabled.
"""

from __future__ import annotations

import json
import time
from pathlib import Path

import pytest

from zippie.bearer_rollback import BearerRollback, DEFAULT_TTL_S, MAX_REASON_LEN, MAX_TTL_S


def _rollback(tmp_path, clock=None):
    return BearerRollback(tmp_path, clock=clock or (lambda: 1000.0))


def test_default_state_is_disabled(tmp_path):
    assert not _rollback(tmp_path).is_enabled()


def test_enable_marks_enabled_and_persists(tmp_path):
    r = _rollback(tmp_path)
    r.enable(ttl_s=3600)
    assert r.is_enabled()
    # A new instance reading the same file sees the enabled state.
    assert BearerRollback(tmp_path, clock=lambda: 1000.0).is_enabled()


def test_disable_clears_enabled(tmp_path):
    r = _rollback(tmp_path)
    r.enable(ttl_s=3600)
    r.disable()
    assert not r.is_enabled()


def test_rollback_expires_after_ttl(tmp_path):
    now = 1000.0
    r = _rollback(tmp_path, clock=lambda: now)
    r.enable(ttl_s=3600)
    assert r.is_enabled()
    # After the TTL has passed, a fresh read reports disabled.
    expired = BearerRollback(tmp_path, clock=lambda: now + 3601)
    assert not expired.is_enabled()
    # And the expiry was persisted back as disabled.
    assert not r.is_enabled()


def test_expired_state_is_reported_as_expired(tmp_path):
    now = 1000.0
    r = _rollback(tmp_path, clock=lambda: now)
    r.enable(ttl_s=3600)
    state = r.state()
    assert state["enabled"] is True
    assert state["expires_at"] == now + 3600
    assert state["expired"] is False
    # After the TTL, the same instance reports expired.
    later = BearerRollback(tmp_path, clock=lambda: now + 3601)
    state = later.state()
    assert state["enabled"] is False
    assert state["expired"] is True


def test_enable_without_ttl_uses_default(tmp_path, monkeypatch):
    r = _rollback(tmp_path)
    monkeypatch.setattr(time, "time", lambda: 1000.0)
    r.enable()
    assert r.state()["expires_at"] == 1000.0 + DEFAULT_TTL_S


def test_enable_rejects_ttl_above_bound(tmp_path):
    r = _rollback(tmp_path)
    with pytest.raises(ValueError, match="ttl_s"):
        r.enable(ttl_s=MAX_TTL_S + 1)
    assert not r.is_enabled()


def test_enable_rejects_boolean_ttl(tmp_path):
    with pytest.raises(ValueError, match="ttl_s"):
        _rollback(tmp_path).enable(ttl_s=True)


def test_enabled_state_without_expiry_fails_closed(tmp_path):
    state_path = tmp_path / "bearer_rollback.json"
    state_path.write_text(json.dumps({"enabled": True}), encoding="utf-8")
    rollback = BearerRollback(tmp_path, clock=lambda: 1000.0)
    assert not rollback.is_enabled()
    assert rollback.state() == {"enabled": False, "expires_at": None, "expired": False}


def test_reason_is_stored_and_published(tmp_path):
    r = _rollback(tmp_path)
    r.enable(ttl_s=3600, reason="cert path broken on leg 3")
    assert r.state()["expires_at"] == 1000.0 + 3600
    raw = json.loads(Path(r.path).read_text(encoding="utf-8"))
    assert raw["reason"] == "cert path broken on leg 3"


def test_state_file_is_not_world_readable(tmp_path):
    r = _rollback(tmp_path)
    r.enable(ttl_s=3600)
    mode = r.path.stat().st_mode & 0o777
    assert mode == 0o600, f"rollback state file mode is {oct(mode)}"


def test_reason_is_bounded(tmp_path):
    r = _rollback(tmp_path)
    r.enable(ttl_s=3600, reason="x" * (MAX_REASON_LEN * 100))
    raw = json.loads((tmp_path / "bearer_rollback.json").read_text())
    assert len(raw["reason"]) == MAX_REASON_LEN


def test_expired_state_reads_disabled_when_persist_fails(tmp_path, monkeypatch, caplog):
    now = [1000.0]
    r = _rollback(tmp_path, clock=lambda: now[0])
    r.enable(ttl_s=60)
    now[0] = 2000.0

    def fail(self):
        raise OSError("read-only state dir")

    monkeypatch.setattr(BearerRollback, "disable", fail)
    assert r.load() == {"enabled": False, "expires_at": 1060.0}
    assert not r.is_enabled()
    assert "could not persist expired bearer rollback" in caplog.text


def test_failed_write_leaves_no_staged_file(tmp_path, monkeypatch):
    r = _rollback(tmp_path)

    def fail(self, target):
        raise OSError("disk full")

    monkeypatch.setattr(Path, "replace", fail)
    with pytest.raises(OSError):
        r.enable(ttl_s=3600)
    assert not (tmp_path / "bearer_rollback.json.new").exists()
