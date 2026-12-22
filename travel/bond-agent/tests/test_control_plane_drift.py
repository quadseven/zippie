"""The control plane compares live status with its own checkout."""

import importlib.util
import io
import json
import os
import subprocess
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch
from urllib.error import URLError

from zippie import build


ROOT = Path(__file__).resolve().parents[3]
CHECKER = ROOT / "scripts" / "check-device-drift.py"
URL = "http://router.example.com/api/status"


def run_check(payload):
    spec = importlib.util.spec_from_file_location("device_drift", CHECKER)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    response = io.BytesIO(json.dumps(payload).encode()) if payload is not None else None
    output = io.StringIO()
    with patch.object(module, "urlopen", return_value=response) as fetch:
        if payload is None:
            fetch.side_effect = URLError("unreachable")
        with redirect_stdout(output):
            code = module.main([URL])
    return code, output.getvalue()


def matching_status():
    return {
        "build": {"fingerprint": build.fingerprint(ROOT / "travel/bond-agent/zippie")},
        "config_sha256": "device-specific-raw-hash",
        "config_repo_sha256": build.normalized_config_fingerprint(
            ROOT / "travel/gl-mt3000/zippie.toml"
        ),
    }


def test_credential_free_device_matches_main():
    code, output = run_check(matching_status())
    assert code == 0
    assert "MATCH" in output


def test_known_stale_fingerprint_fails():
    payload = matching_status()
    payload["build"]["fingerprint"] = "0" * 16
    code, output = run_check(payload)
    assert code == 2
    assert "DRIFT" in output


def test_config_drift_fails():
    payload = matching_status()
    payload["config_repo_sha256"] = "0" * 64
    code, output = run_check(payload)
    assert code == 2
    assert "config" in output


def test_unreachable_is_clear_and_does_not_fail_drift():
    code, output = run_check(None)
    assert code == 0
    assert "UNREACHABLE" in output
    assert "DRIFT" not in output


def test_every_configured_device_is_checked():
    spec = importlib.util.spec_from_file_location("device_drift", CHECKER)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    stale = matching_status()
    stale["build"]["fingerprint"] = "0" * 16
    output = io.StringIO()
    with patch.object(
        module, "urlopen", side_effect=[URLError("offline"), io.BytesIO(json.dumps(stale).encode())]
    ) as fetch:
        with redirect_stdout(output):
            code = module.main([URL, URL])
    assert code == 2
    assert fetch.call_count == 2
    assert "UNREACHABLE device-1" in output.getvalue()
    assert "DRIFT device-2" in output.getvalue()
    assert "Compared 1 of 2 configured targets" in output.getvalue()


def test_router_without_token_exits_quietly(tmp_path):
    env = os.environ.copy()
    env.pop("ZIPPIE_GH_TOKEN", None)
    env["ZIPPIE_WATCHDOG_PERSIST_DIR"] = str(tmp_path)
    result = subprocess.run(
        ["sh", str(ROOT / "travel/gl-mt3000/drift-check.sh")],
        env=env,
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert result.returncode == 0
    assert len(result.stdout.splitlines()) == 1
    assert "token" in result.stdout.lower()


def load_checker():
    spec = importlib.util.spec_from_file_location("device_drift", CHECKER)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_no_url_is_a_usage_error_by_default(monkeypatch):
    monkeypatch.delenv("ZIPPIE_STATUS_URLS", raising=False)
    module = load_checker()
    with patch.object(module, "urlopen") as fetch:
        try:
            module.main([])
        except SystemExit as exc:
            assert exc.code == 2
        else:
            raise AssertionError("an unset URL list must not pass silently")
    fetch.assert_not_called()


def test_the_scheduled_run_reports_an_unset_secret_as_not_configured(monkeypatch):
    monkeypatch.setenv("ZIPPIE_STATUS_URLS", " ")
    module = load_checker()
    output = io.StringIO()
    with patch.object(module, "urlopen") as fetch, redirect_stdout(output):
        code = module.main(["--skip-unset"])
    assert code == 0
    fetch.assert_not_called()
    assert "NOT CONFIGURED" in output.getvalue()
    assert "::warning" in output.getvalue()
    assert "MATCH" not in output.getvalue()


def test_skip_unset_still_fails_on_drift():
    payload = matching_status()
    payload["build"]["fingerprint"] = "0" * 16
    module = load_checker()
    output = io.StringIO()
    with patch.object(module, "urlopen", return_value=io.BytesIO(json.dumps(payload).encode())):
        with redirect_stdout(output):
            code = module.main(["--skip-unset", URL])
    assert code == 2
    assert "DRIFT" in output.getvalue()


def test_the_scheduled_workflow_passes_skip_unset():
    text = (ROOT / ".github/workflows/check.device-drift.yml").read_text()
    assert "check-device-drift.py --skip-unset" in text


def test_scheduled_comparison_coverage(monkeypatch, capsys):
    urls = [f"https://device-{i}.example.com/api/status" for i in range(3)]
    monkeypatch.setenv("ZIPPIE_STATUS_URLS", f" {urls[0]}\n{urls[1]}\t{urls[2]} ")
    module = load_checker()
    responses = [
        io.BytesIO(json.dumps(matching_status()).encode()),
        URLError("offline"),
        io.BytesIO(b"{}"),
    ]
    with patch.object(module, "urlopen", side_effect=responses) as fetch:
        assert module.main(["--skip-unset"]) == 2
    assert [call.args[0] for call in fetch.call_args_list] == urls
    output = capsys.readouterr().out
    assert "MATCH device-1" in output
    assert "UNREACHABLE device-2" in output
    assert "INVALID device-3" in output
    assert "Compared 1 of 3 configured targets" in output
    assert "example.com" not in output
