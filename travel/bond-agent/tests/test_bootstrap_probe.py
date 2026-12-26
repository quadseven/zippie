"""Tests for the cold-start Android HTTP connectivity-probe responder (#18).

When the router boots with no WAN and no carrying leg yet, Android probes
http://connectivitycheck.gstatic.com/generate_204 (HTTP) and
https://www.google.com/generate_204 (HTTPS). Answering the HTTP probe locally
with 204 while no leg carries puts Android into PARTIAL_CONNECTIVITY instead of
NO_INTERNET so it stays associated long enough for the Wi-Fi-pinned companion
app (D23) to announce its cellular leg.

Load-bearing invariants pinned here:
  - Only connectivitycheck.gstatic.com is overridden in dnsmasq, never
    captive.apple.com (lan-health.sh) and never www.google.com.
  - The iptables redirect targets only the dedicated probe address on br-lan
    port 80, leaving the router's own admin UI on port 80 untouched.
  - Arming and disarming are edge-triggered (no per-tick churn).
  - Once any leg is carrying, or on shutdown/teardown, all artifacts are
    removed and the console stops returning 204 (fail closed).
"""

from __future__ import annotations

import http.client
import logging
import socket
import threading
from http.server import ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest

from zippie import console
from zippie.agent import BondAgent
from zippie.bootstrap_probe import (
    DEFAULT_PROBE_HOST,
    DEFAULT_PROBE_IP,
    PROBE_CHAIN,
    BootstrapConnectivityProbe,
    clear_probe_artifacts,
)
from zippie.config import parse_config
from zippie.dynamic import DynamicLegs
from zippie.models import PathState
from zippie.pairing import PairingRequests


class _FakeRunner:
    """Records subprocess calls and simulates iptables/dnsmasq return codes."""

    def __init__(self, *, present_jumps: set[tuple[str, str]] | None = None) -> None:
        self.calls: list[list[str]] = []
        self.present_jumps: set[tuple[str, str]] = set(present_jumps or ())

    def __call__(self, args: list[str], *, check: bool = False) -> Any:
        self.calls.append(list(args))

        class _Proc:
            def __init__(self, rc: int) -> None:
                self.returncode = rc
                self.stdout = ""
                self.stderr = ""

        if args[:3] == ["iptables", "-t", "nat"]:
            if len(args) >= 6 and args[3] == "-C" and args[5] == "-j":
                key = (args[4], args[6])
                return _Proc(0 if key in self.present_jumps else 1)
            if len(args) >= 7 and args[3] == "-I" and args[6] == "-j":
                self.present_jumps.add((args[4], args[7]))
                return _Proc(0)
            if len(args) >= 6 and args[3] == "-D" and args[5] == "-j":
                key = (args[4], args[6])
                if key in self.present_jumps:
                    self.present_jumps.remove(key)
                    return _Proc(0)
                return _Proc(1)
        return _Proc(0)


def test_arms_only_android_http_probe_when_no_leg_carries(tmp_path: Path):
    dnsmasq_dir = tmp_path / "dnsmasq.d"
    dnsmasq_dir.mkdir()
    runner = _FakeRunner()
    probe = BootstrapConnectivityProbe(
        enabled=True,
        console_port=8787,
        dnsmasq_dir=dnsmasq_dir,
        dnsmasq_service="/etc/init.d/dnsmasq",
        run_cmd=runner,
        lan_address="127.0.0.1",
    )

    assert probe.active is False
    changed = probe.sync(any_leg_carrying=False)
    assert changed is True
    assert probe.active is True

    conf = dnsmasq_dir / "99-zippie-bootstrap-probe.conf"
    assert conf.is_file()
    text = conf.read_text(encoding="utf-8")
    assert f"address=/{DEFAULT_PROBE_HOST}/{DEFAULT_PROBE_IP}" in text
    # Must never spoof Apple's captive check (lan-health.sh) or google.com.
    assert "captive.apple.com" not in text
    assert "www.google.com" not in text

    assert any(
        c
        == [
            "iptables",
            "-t",
            "nat",
            "-A",
            PROBE_CHAIN,
            "-i",
            "br-lan",
            "-d",
            f"{DEFAULT_PROBE_IP}/32",
            "-p",
            "tcp",
            "--dport",
            "80",
            "-j",
            "REDIRECT",
            "--to-ports",
            "8787",
        ]
        for c in runner.calls
    )
    assert ["/etc/init.d/dnsmasq", "reload"] in runner.calls
    probe.disarm()


def test_sync_is_edge_triggered_and_idempotent(tmp_path: Path):
    dnsmasq_dir = tmp_path / "dnsmasq.d"
    dnsmasq_dir.mkdir()
    runner = _FakeRunner()
    probe = BootstrapConnectivityProbe(
        enabled=True,
        console_port=8787,
        dnsmasq_dir=dnsmasq_dir,
        dnsmasq_service="/etc/init.d/dnsmasq",
        run_cmd=runner,
        lan_address="127.0.0.1",
    )

    assert probe.sync(any_leg_carrying=False) is True
    calls_after_arm = len(runner.calls)

    # Repeated ticks with no carrying leg must not touch disk or iptables.
    assert probe.sync(any_leg_carrying=False) is False
    assert probe.sync(any_leg_carrying=False) is False
    assert len(runner.calls) == calls_after_arm
    probe.disarm()


def test_disarms_when_leg_carries_and_rearms_if_all_legs_drop(tmp_path: Path):
    dnsmasq_dir = tmp_path / "dnsmasq.d"
    dnsmasq_dir.mkdir()
    runner = _FakeRunner()
    probe = BootstrapConnectivityProbe(
        enabled=True,
        console_port=8787,
        dnsmasq_dir=dnsmasq_dir,
        dnsmasq_service="/etc/init.d/dnsmasq",
        run_cmd=runner,
        lan_address="127.0.0.1",
    )

    probe.sync(any_leg_carrying=False)
    conf = dnsmasq_dir / "99-zippie-bootstrap-probe.conf"
    assert conf.is_file()

    assert probe.sync(any_leg_carrying=True) is True
    assert probe.active is False
    assert not conf.exists()
    assert ("PREROUTING", PROBE_CHAIN) not in runner.present_jumps

    # Steady carrying state is a no-op.
    calls_after_disarm = len(runner.calls)
    assert probe.sync(any_leg_carrying=True) is False
    assert len(runner.calls) == calls_after_disarm

    # All legs drop -> re-arms for recovery.
    assert probe.sync(any_leg_carrying=False) is True
    assert probe.active is True
    assert conf.is_file()
    probe.disarm()


def test_disabled_probe_never_arms_or_runs_commands(tmp_path: Path):
    dnsmasq_dir = tmp_path / "dnsmasq.d"
    dnsmasq_dir.mkdir()
    runner = _FakeRunner()
    probe = BootstrapConnectivityProbe(
        enabled=False,
        console_port=8787,
        dnsmasq_dir=dnsmasq_dir,
        dnsmasq_service="/etc/init.d/dnsmasq",
        run_cmd=runner,
        lan_address="127.0.0.1",
    )

    assert probe.sync(any_leg_carrying=False) is False
    assert probe.active is False
    assert list(dnsmasq_dir.iterdir()) == []
    assert runner.calls == []


def test_missing_dnsmasq_dir_degrades_softly(tmp_path: Path):
    runner = _FakeRunner()
    probe = BootstrapConnectivityProbe(
        enabled=True,
        console_port=8787,
        dnsmasq_dir=tmp_path / "missing",
        dnsmasq_service="/etc/init.d/dnsmasq",
        run_cmd=runner,
        lan_address="127.0.0.1",
    )

    # Without dnsmasq's include directory, do not install a responder that
    # clients cannot resolve or reach.
    assert probe.sync(any_leg_carrying=False) is False
    assert probe.active is False
    probe.disarm()
    assert probe.active is False


def test_redirect_failure_logs_when_dropin_cleanup_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
):
    dnsmasq_dir = tmp_path / "dnsmasq.d"
    dnsmasq_dir.mkdir()
    runner = _FakeRunner()
    probe = BootstrapConnectivityProbe(
        enabled=True,
        console_port=0,
        dnsmasq_dir=dnsmasq_dir,
        dnsmasq_service="",
        run_cmd=runner,
        lan_address="127.0.0.1",
    )
    dropin = dnsmasq_dir / "99-zippie-bootstrap-probe.conf"
    real_unlink = Path.unlink

    def fail_redirect() -> None:
        raise OSError("redirect unavailable")

    def fail_dropin_unlink(path: Path, *args: Any, **kwargs: Any) -> None:
        if path == dropin:
            raise OSError("read-only directory")
        real_unlink(path, *args, **kwargs)

    monkeypatch.setattr(probe, "_install_redirect", fail_redirect)
    monkeypatch.setattr(Path, "unlink", fail_dropin_unlink)
    with caplog.at_level(logging.WARNING, logger="zippie.bootstrap_probe"):
        assert probe.sync(any_leg_carrying=False) is False

    assert probe.active is False
    assert probe._http_server is None
    assert dropin.exists()
    assert "could not remove" in caplog.text
    monkeypatch.undo()
    real_unlink(dropin)


def test_lan_listener_answers_only_probe_paths(tmp_path: Path):
    dnsmasq_dir = tmp_path / "dnsmasq.d"
    dnsmasq_dir.mkdir()
    probe = BootstrapConnectivityProbe(
        enabled=True,
        console_port=0,
        dnsmasq_dir=dnsmasq_dir,
        dnsmasq_service="",
        run_cmd=_FakeRunner(),
        lan_address="127.0.0.1",
        console_host="127.0.0.2",  # not on the LAN address
    )

    assert probe.sync(any_leg_carrying=False) is True
    assert probe._http_server is not None
    assert probe._http_server.server_address[0] == "127.0.0.1"
    port = probe._http_server.server_address[1]
    status, headers, body = _http_request(port, "GET", "/generate_204")
    assert status == 204
    assert body == b""
    assert headers.get("cache-control") == "no-store"
    assert _http_request(port, "GET", "/api/status")[0] == 404

    probe.disarm()
    assert probe._http_server is None


def _probe_agent(
    tmp_path: Path,
    *,
    datapath: str = "packet",
    dashboard_host: str = "127.0.0.1",
    dashboard_port: int = 0,
) -> BondAgent:
    cfg = parse_config(
        {
            "agent": {
                "private_key": "cGtleQ==",
                "state_dir": str(tmp_path),
                "run_dir": str(tmp_path / "run"),
                "dashboard_host": dashboard_host,
                "dashboard_port": dashboard_port,
            },
            "home": {
                "endpoint": "home.example:51900",
                "server_public_key": "c2VydmVy",
                "address_cidr": "198.51.100.10/24",
                "ports": [51900],
            },
            "policy": {
                "datapath": datapath,
                "transport_port": 51830,
                "mode": "aggregate",
                "bootstrap_connectivity_probe": True,
            },
            "paths": [{"name": "att", "interface": "eth0", "tier": 1}],
        }
    )
    return BondAgent(cfg)


@pytest.mark.parametrize(
    ("dashboard_host", "own_listener"),
    [("0.0.0.0", False), ("127.0.0.1", False), ("127.0.0.2", True)],  # noqa: S104  # the router's own setting, the case under test.
)
def test_the_running_agent_answers_the_probe_on_the_lan_address(
    tmp_path: Path, dashboard_host: str, own_listener: bool
):
    """With the console on every address, as the travel router has it, a second
    listener on the LAN address found the port taken and the probe never armed.
    127.0.0.1 stands for the LAN address."""
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    agent = _probe_agent(tmp_path, dashboard_host=dashboard_host, dashboard_port=port)
    probe = agent._bootstrap_probe
    probe.dnsmasq_dir = tmp_path / "dnsmasq.d"
    probe.dnsmasq_dir.mkdir()
    probe.lan_address = "127.0.0.1"
    probe._run_cmd = _FakeRunner()
    agent.start_dashboard()
    try:
        agent._sync_bootstrap_probe()
        assert agent.bootstrap_probe_active() is True
        assert (probe._http_server is not None) is own_listener
        assert _http_request(port, "GET", "/generate_204")[0] == 204
    finally:
        probe.disarm()
        # The console keeps the port, and must stop faking the answer.
        if not own_listener:
            assert _http_request(port, "GET", "/generate_204")[0] == 404
        agent.stop_dashboard()


def test_clear_probe_artifacts_removes_stale_file_and_chain(tmp_path: Path):
    dnsmasq_dir = tmp_path / "dnsmasq.d"
    dnsmasq_dir.mkdir()
    conf = dnsmasq_dir / "99-zippie-bootstrap-probe.conf"
    conf.write_text("address=/connectivitycheck.gstatic.com/198.18.0.204\n", encoding="utf-8")
    runner = _FakeRunner(present_jumps={("PREROUTING", PROBE_CHAIN)})

    clear_probe_artifacts(
        dnsmasq_dir=dnsmasq_dir,
        dnsmasq_service="/etc/init.d/dnsmasq",
        run_cmd=runner,
    )

    assert not conf.exists()
    assert ("PREROUTING", PROBE_CHAIN) not in runner.present_jumps
    assert ["/etc/init.d/dnsmasq", "reload"] in runner.calls


def test_policy_config_parses_bootstrap_connectivity_probe():
    base = {
        "home": {"endpoint": "home.example:51900", "server_public_key": "c2VydmVy"},
        "paths": [{"name": "eth", "interface": "eth0"}],
    }
    assert parse_config(base).policy.bootstrap_connectivity_probe is True

    disabled = dict(base, policy={"bootstrap_connectivity_probe": False})
    assert parse_config(disabled).policy.bootstrap_connectivity_probe is False


class _ProbeSeam:
    def __init__(self, active: bool) -> None:
        self.dynamic = DynamicLegs()
        self.pairing = PairingRequests()
        self._active = active

    def console_token(self) -> str:
        return "tok"

    def status_dict(self) -> dict[str, Any]:
        return {}

    def set_leg_fields(self, name: str, fields: dict[str, Any]) -> dict[str, Any]:
        return {}

    def series_payload(self, since: int | None) -> dict[str, Any]:
        return {}

    def discovery_roster(self) -> list[dict[str, Any]]:
        return []

    def bootstrap_probe_active(self) -> bool:
        return self._active


def _http_request(port: int, method: str, path: str) -> tuple[int, dict[str, str], bytes]:
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    try:
        conn.request(method, path)
        resp = conn.getresponse()
        body = resp.read()
        headers = {k.lower(): v for k, v in resp.getheaders()}
        return resp.status, headers, body
    finally:
        conn.close()


def test_console_serves_204_only_while_bootstrap_probe_active():
    seam = _ProbeSeam(active=True)
    server = ThreadingHTTPServer(("127.0.0.1", 0), console.make_handler(seam))
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        for method, path in (
            ("GET", "/generate_204"),
            ("GET", "/gen_204"),
            ("HEAD", "/generate_204"),
        ):
            status, headers, body = _http_request(port, method, path)
            assert status == 204
            assert body == b""
            assert headers.get("cache-control") == "no-store"

        # Apple's captive check must never be faked by the console.
        status, _, _ = _http_request(port, "GET", "/hotspot-detect.html")
        assert status == 404

        # Once a leg carries (active -> False), probes fail closed with 404.
        seam._active = False
        for method, path in (("GET", "/generate_204"), ("HEAD", "/generate_204")):
            status, _, _ = _http_request(port, method, path)
            assert status == 404
    finally:
        server.shutdown()
        server.server_close()


@pytest.mark.parametrize("datapath", ["packet", "route"])
def test_agent_arms_bootstrap_probe_without_receive_evidence(tmp_path: Path, datapath: str):
    agent = _probe_agent(tmp_path, datapath=datapath)
    path = agent.paths[0]
    path.state = PathState.UP
    path.effective_weight = 1
    runner = _FakeRunner()
    dnsmasq_dir = tmp_path / "dnsmasq.d"
    dnsmasq_dir.mkdir()
    agent._bootstrap_probe = BootstrapConnectivityProbe(
        enabled=True,
        console_port=8787,
        dnsmasq_dir=dnsmasq_dir,
        dnsmasq_service="/etc/init.d/dnsmasq",
        run_cmd=runner,
        lan_address="127.0.0.1",
    )

    agent._sync_bootstrap_probe()
    assert agent.bootstrap_probe_active() is True
    assert (dnsmasq_dir / "99-zippie-bootstrap-probe.conf").is_file()

    agent._bootstrap_probe.disarm()
    assert agent.bootstrap_probe_active() is False
    assert not (dnsmasq_dir / "99-zippie-bootstrap-probe.conf").exists()
