import json
import socket
import subprocess
import threading
from types import SimpleNamespace
from unittest.mock import Mock, call

import pytest

from zippie import net, wifi
from zippie.agent import BondAgent
from zippie.config import parse_config


@pytest.fixture
def resolver(tmp_path, monkeypatch):
    service = tmp_path / "nextdns"
    service.touch(mode=0o755)
    probe = SimpleNamespace(
        now=0.0,
        running=True,
        port_answers=Mock(return_value=True),
        query_answers=Mock(return_value=True),
    )

    def service_command(args, **_kwargs):
        assert args[0] == str(service)
        if args[1:] == ["status"]:
            return subprocess.CompletedProcess(args, 0 if probe.running else 1)
        assert args[1:] == ["restart"]
        return subprocess.CompletedProcess(args, 0)

    monkeypatch.delenv("ZIPPIE_DRY_RUN", raising=False)
    monkeypatch.delenv("DD_API_KEY", raising=False)
    monkeypatch.delenv("DD_AGENT_HOST", raising=False)
    commands = Mock(side_effect=service_command)
    monkeypatch.setattr(net, "run_or_dry", commands)
    monkeypatch.setattr(net, "resolver_port_answers", probe.port_answers)
    monkeypatch.setattr(net, "resolver_query_answers", probe.query_answers)
    monkeypatch.setattr(net, "_reload_events", 0)
    run_dir = tmp_path / "run"
    agent = BondAgent(
        parse_config(
            {
                "agent": {"state_dir": str(tmp_path), "run_dir": str(run_dir)},
                "home": {"endpoint": "home.example.com:51900"},
                "policy": {
                    "resolver_kick_service": str(service),
                    "resolver_kick_min_interval_s": 0,
                },
            }
        )
    )
    agent.prepare_dirs()
    monkeypatch.setattr(agent.resolver_watchdog, "_clock", lambda: probe.now)
    # Keep the real control tick and status writer, with no live bond to manage.
    monkeypatch.setattr(wifi, "auto_join_configured", lambda *_args: None)
    for name in (
        "match_interfaces",
        "ensure_tunnels",
        "apply_policy",
        "_resolve_home_ip",
        "_sync_bootstrap_probe",
    ):
        monkeypatch.setattr(agent, name, lambda *_args: None)
    agent.telemetry = Mock()

    def tick(now):
        probe.now = now
        agent.loop_once()

    def restarts():
        return sum(
            command.args == ([str(service), "restart"],) for command in commands.call_args_list
        )

    def status():
        return json.loads((run_dir / "status.json").read_text(encoding="utf-8"))

    return SimpleNamespace(
        probe=probe, tick=tick, restarts=restarts, counts=agent.telemetry.emit_count, status=status
    )


@pytest.mark.parametrize(
    ("running", "answers", "reason"),
    [(False, True, "service not running"), (True, False, "port 53 not answering")],
    ids=["stopped-service", "silent-port"],
)
def test_two_failed_checks_restart_once_and_emit_one_count(
    resolver, running, answers, reason, caplog
):
    resolver.probe.running = running
    resolver.probe.port_answers.return_value = answers

    resolver.tick(0)
    resolver.tick(29)
    assert resolver.restarts() == 0
    resolver.counts.assert_not_called()

    resolver.tick(30)

    assert resolver.restarts() == 1
    resolver.counts.assert_called_once_with("resolver_watchdog_restart", 1, [])
    assert [msg for msg in caplog.messages if msg.startswith("resolver_watchdog_restart:")] == [
        f"resolver_watchdog_restart: {reason}"
    ]
    if running:
        assert resolver.probe.port_answers.call_args_list == [
            call("127.0.0.1", 53, timeout_s=2.0),
            call("127.0.0.1", 53, timeout_s=2.0),
        ]


def test_a_good_check_breaks_the_failure_streak(resolver):
    resolver.probe.port_answers.return_value = False
    resolver.tick(0)
    resolver.probe.port_answers.return_value = True
    resolver.tick(30)
    resolver.probe.port_answers.return_value = False
    resolver.tick(60)

    assert resolver.restarts() == 0
    resolver.counts.assert_not_called()


def test_continuous_failure_waits_five_minutes_between_restarts(resolver):
    resolver.probe.running = False
    resolver.tick(0)
    resolver.tick(30)

    for now in range(60, 330, 30):
        resolver.tick(now)
        assert resolver.restarts() == 1
        resolver.counts.assert_called_once_with("resolver_watchdog_restart", 1, [])

    resolver.tick(330)
    assert resolver.restarts() == 2
    assert resolver.counts.call_args_list == [call("resolver_watchdog_restart", 1, [])] * 2


def test_status_json_reports_the_latest_watchdog_check(resolver):
    resolver.probe.port_answers.return_value = False
    resolver.tick(0)
    status = resolver.status()
    assert status["resolver_watchdog_last_check"] is False
    assert status["resolver_watchdog"]["last_check"] is False
    assert status["resolver_watchdog"]["last_failure"] == "port 53 not answering"

    resolver.probe.port_answers.return_value = True
    resolver.tick(30)
    status = resolver.status()
    assert status["resolver_watchdog_last_check"] is True
    assert status["resolver_watchdog"]["last_check"] is True
    assert status["resolver_watchdog"]["last_failure"] is None


# ------------------------------------------------------------------ upstream
# 2026-12-21: the resolver client wedged three times in a day. Every forwarded
# query timed out ("doh resolve: context deadline exceeded") while the process
# was running and the router's port 53 still answered, so the checks above never
# failed. The probe below sends a real query to the client's own listener, and a
# kick needs several failures inside a window because the third wedge cleared
# itself after about a minute and a half.
PROBE = call("127.0.0.1", 5342, "example.com", timeout_s=2.0)


def test_the_upstream_probe_runs_once_a_minute_not_every_tick(resolver):
    for now in (0, 30, 60, 90, 120):
        resolver.tick(now)
    assert resolver.probe.query_answers.call_args_list == [PROBE] * 3


def test_a_wedged_client_with_a_live_port_is_kicked_on_the_third_failed_probe(resolver, caplog):
    resolver.probe.query_answers.return_value = False
    for now in (0, 30, 60, 90):
        resolver.tick(now)
    assert resolver.restarts() == 0
    resolver.tick(120)
    assert resolver.restarts() == 1
    resolver.counts.assert_called_once_with("resolver_watchdog_restart", 1, [])
    assert any(
        m.startswith("resolver_watchdog_restart: upstream query failed 3 of")
        for m in caplog.messages
    )


def test_a_wedge_that_clears_itself_inside_the_window_is_not_kicked(resolver):
    resolver.probe.query_answers.return_value = False
    resolver.tick(0)
    resolver.tick(60)
    resolver.probe.query_answers.return_value = True
    for now in range(120, 400, 60):
        resolver.tick(now)
    assert resolver.restarts() == 0


def test_failures_older_than_the_window_are_forgotten(resolver):
    resolver.probe.query_answers.return_value = False
    resolver.tick(0)
    resolver.tick(60)
    resolver.probe.query_answers.return_value = True
    resolver.tick(120)
    resolver.probe.query_answers.return_value = False
    resolver.tick(400)
    assert resolver.restarts() == 0


def test_a_wedge_that_continues_is_kicked_at_most_once_per_cooldown(resolver):
    resolver.probe.query_answers.return_value = False
    for now in range(0, 420, 60):
        resolver.tick(now)
    assert resolver.restarts() == 1
    resolver.tick(420)
    assert resolver.restarts() == 2


def test_the_anycast_style_service_check_stays_a_separate_signal(resolver):
    resolver.probe.running = False
    resolver.tick(0)
    resolver.tick(30)
    assert resolver.restarts() == 1
    assert resolver.probe.query_answers.call_args_list == [PROBE]


def test_a_network_reload_by_the_agent_kicks_the_client_once(resolver):
    resolver.tick(0)
    net.note_reload("test: interface bounced")
    resolver.tick(30)
    assert resolver.restarts() == 1
    resolver.tick(60)
    assert resolver.restarts() == 1


def test_reloads_in_a_burst_do_not_restart_dns_every_time(resolver):
    resolver.tick(0)
    net.note_reload("a")
    resolver.tick(30)
    net.note_reload("b")
    resolver.tick(60)
    assert resolver.restarts() == 1
    resolver.tick(120)
    assert resolver.restarts() == 2


def test_an_empty_probe_name_turns_the_upstream_probe_off(tmp_path, monkeypatch):
    probe = Mock(return_value=False)
    monkeypatch.setattr(net, "resolver_query_answers", probe)
    wd = net.ResolverWatchdog(None, upstream_name="", clock=lambda: 0.0)
    wd.tick(0, force=True)
    probe.assert_not_called()


def test_the_probe_knobs_load_from_config():
    cfg = parse_config(
        {
            "home": {"endpoint": "home.example.com:51900"},
            "policy": {"resolver_probe_port": 5353, "resolver_probe_name": "probe.example"},
        }
    )
    assert (cfg.policy.resolver_probe_port, cfg.policy.resolver_probe_name) == (
        5353,
        "probe.example",
    )
    default = parse_config({"home": {"endpoint": "home.example.com:51900"}})
    assert (default.policy.resolver_probe_port, default.policy.resolver_probe_name) == (
        5342,
        "example.com",
    )


# ------------------------------------------------- the real query on the wire
def _dns_server(rcode, *, reply=True, txid_xor=0):
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.bind(("127.0.0.1", 0))
    seen = []

    def serve():
        data, addr = sock.recvfrom(512)
        seen.append(data)
        if reply:
            tid = (int.from_bytes(data[:2], "big") ^ txid_xor).to_bytes(2, "big")
            sock.sendto(tid + bytes([0x81, 0x80 | rcode]) + data[4:], addr)

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    return sock, thread, seen


@pytest.mark.parametrize(
    ("rcode", "reply", "txid_xor", "answers"),
    [
        (0, True, 0, True),
        (3, True, 0, True),
        (2, True, 0, False),
        (5, True, 0, False),
        (0, False, 0, False),
        (0, True, 1, False),
    ],
    ids=["noerror", "nxdomain", "servfail", "refused", "silence", "wrong-id"],
)
def test_the_probe_judges_the_reply_code_not_just_that_something_came_back(
    rcode, reply, txid_xor, answers
):
    sock, thread, seen = _dns_server(rcode, reply=reply, txid_xor=txid_xor)
    try:
        port = sock.getsockname()[1]
        assert (
            net.resolver_query_answers("127.0.0.1", port, "example.com", timeout_s=0.5) is answers
        )
        thread.join(2)
        assert seen[0][12:] == b"\x07example\x03com\x00\x00\x01\x00\x01"
    finally:
        sock.close()
