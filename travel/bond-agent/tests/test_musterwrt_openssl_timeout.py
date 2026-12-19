"""An openssl step that never returns must not hold the muster refresh forever.

`musterwrt._openssl` carries every local step of the router's muster identity:
signing the nonce, reading the certificate's end date, deriving public keys and
generating the renewal CSR. `muster-refresh.sh` runs it hourly from cron with no
lock and no outer timeout, so a hung openssl would stack one stuck process per
hour and the refresh would never finish. The step is bounded, and running past
the bound is reported as `Unreachable`, the same error a failed openssl gives.

See #536.
"""

from __future__ import annotations

import os
import stat
import threading
import time
from pathlib import Path

import pytest

from zippie import musterwrt


def _stand_in_openssl(directory: Path, body: str) -> None:
    script = directory / "openssl"
    script.write_text("#!/bin/sh\n" + body + "\n")
    script.chmod(script.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)


def _call_in_thread(fn, wait_s: float):
    """Run fn in a thread; return (finished, result, error, elapsed)."""
    outcome: dict = {}

    def target() -> None:
        try:
            outcome["result"] = fn()
        except BaseException as exc:  # noqa: BLE001 - the test inspects it
            outcome["error"] = exc

    started = time.monotonic()
    worker = threading.Thread(target=target, daemon=True)
    worker.start()
    worker.join(wait_s)
    return (
        not worker.is_alive(),
        outcome.get("result"),
        outcome.get("error"),
        time.monotonic() - started,
    )


@pytest.fixture
def hung_openssl(tmp_path, monkeypatch):
    # `exec sleep` so the killed child is the sleeper itself, with no orphan
    # holding the captured pipes open after the timeout fires.
    _stand_in_openssl(tmp_path, "exec sleep 30")
    monkeypatch.setenv("PATH", f"{tmp_path}{os.pathsep}{os.environ.get('PATH', '')}")
    monkeypatch.setattr(musterwrt, "_OPENSSL_TIMEOUT_S", 0.05, raising=False)


def test_a_hung_openssl_step_is_bounded_and_reported_unreachable(hung_openssl):
    finished, result, error, elapsed = _call_in_thread(
        lambda: musterwrt._openssl(["version"]), wait_s=5.0
    )
    assert finished, "an openssl step that never returns held the caller past 5 s"
    assert result is None
    assert isinstance(error, musterwrt.Unreachable), error
    assert "did not finish" in str(error)
    assert elapsed < 5.0


def test_a_hung_signing_step_is_unreachable_not_a_hang(hung_openssl, tmp_path):
    key = tmp_path / "device.key"
    key.write_text("not read by the stand-in\n")
    finished, _, error, _ = _call_in_thread(lambda: musterwrt.sign_nonce("nonce", key), wait_s=5.0)
    assert finished
    assert isinstance(error, musterwrt.Unreachable), error


def test_a_hung_certificate_read_is_reported_not_hung(hung_openssl):
    # expires_in_days re-raises Unreachable as Refused: either way the hourly
    # check ends and says something, instead of never returning.
    finished, _, error, _ = _call_in_thread(
        lambda: musterwrt.expires_in_days("-----BEGIN CERTIFICATE-----\n"), wait_s=5.0
    )
    assert finished
    assert isinstance(error, musterwrt.Refused), error


def test_a_quick_openssl_step_still_returns_its_output(tmp_path, monkeypatch):
    _stand_in_openssl(tmp_path, "cat")
    monkeypatch.setenv("PATH", f"{tmp_path}{os.pathsep}{os.environ.get('PATH', '')}")
    assert musterwrt._openssl(["dgst"], stdin=b"payload") == b"payload"


def test_the_default_bound_is_finite_and_generous():
    # Long enough for a CSR on slow router hardware, short enough that an
    # hourly run ends well before the next one starts.
    assert 5 <= musterwrt._OPENSSL_TIMEOUT_S <= 120
