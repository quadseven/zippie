import json
import socket
import subprocess
import threading
from types import SimpleNamespace
from unittest.mock import Mock, call

import pytest

from zippie import net, telemetry, wifi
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
        names_answer=Mock(return_value=True),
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
    monkeypatch.setattr(net, "client_names_answer", probe.names_answer)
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


# --------------------------------------------- names for the router's clients
def test_names_are_asked_on_port_53_and_never_in_the_same_tick_as_the_upstream(resolver):
    """Both questions can wait out their timeout in the agent's control loop."""
    asked = []
    resolver.probe.query_answers.side_effect = lambda *a, **k: asked.append("upstream") or True
    resolver.probe.names_answer.side_effect = lambda *a, **k: asked.append("names") or True
    for now in range(0, 600, 30):
        before = len(asked)
        resolver.tick(now)
        assert len(asked) - before <= 1
    assert asked.count("upstream") == 10
    assert asked.count("names") == 2, "every five minutes: each is a new name in a log"
    assert resolver.probe.names_answer.call_args == call(
        "127.0.0.1", 53, "example.com", timeout_s=2.0
    )


def test_names_that_stop_resolving_are_noticed_and_restart_nothing(resolver, caplog):
    resolver.tick(0)
    assert resolver.status()["resolver_watchdog"]["names_ok"] is None
    resolver.probe.names_answer.return_value = False
    for now in range(30, 1200, 30):
        resolver.tick(now)
    assert resolver.status()["resolver_watchdog"]["names_ok"] is False
    assert "resolver: names do not resolve for clients behind the router" in caplog.messages
    assert resolver.restarts() == 0
    resolver.counts.assert_not_called()

    resolver.probe.names_answer.return_value = True
    for now in range(1200, 1500, 30):
        resolver.tick(now)
    assert resolver.status()["resolver_watchdog"]["names_ok"] is True


@pytest.mark.parametrize(("names_ok", "sent"), [(None, []), (True, [1]), (False, [0])])
def test_the_names_check_is_sent_as_a_number_once_it_was_asked(names_ok, sent):
    samples = telemetry._samples({"resolver_watchdog": {"names_ok": names_ok}}, telemetry._Deltas())
    assert [value for name, value, _ in samples if name == "client_names_ok"] == sent


# ------------------------------------------------- the real query on the wire
def _dns_server(rcode, *, reply=True, txid_xor=0, answers=1):
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.bind(("127.0.0.1", 0))
    seen = []

    def serve():
        data, addr = sock.recvfrom(512)
        seen.append(data)
        if reply:
            tid = (int.from_bytes(data[:2], "big") ^ txid_xor).to_bytes(2, "big")
            counts = b"\x00\x01" + answers.to_bytes(2, "big") + b"\x00\x00\x00\x00"
            record = b"\xc0\x0c\x00\x01\x00\x01\x00\x00\x00\x3c\x00\x04\xc0\x00\x02\x01"
            sock.sendto(
                tid + bytes([0x81, 0x80 | rcode]) + counts + data[12:] + record * answers, addr
            )

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    return sock, thread, seen


# rcode, answers in the reply, sent at all, id changed; then whether the
# upstream's question and the clients' question take it as good.
REPLIES = {
    "answer": (0, 1, True, 0, True, True),
    "no-answer": (0, 0, True, 0, False, True),
    "nxdomain": (3, 0, True, 0, False, True),
    "servfail": (2, 0, True, 0, False, False),
    "refused": (5, 0, True, 0, False, False),
    "silence": (0, 1, False, 0, False, False),
    "wrong-id": (0, 1, True, 1, False, False),
}


@pytest.mark.parametrize(
    ("rcode", "answers", "reply", "txid_xor", "upstream_ok", "names_ok"),
    REPLIES.values(),
    ids=REPLIES,
)
def test_each_question_judges_the_reply_not_just_that_something_came_back(
    rcode, answers, reply, txid_xor, upstream_ok, names_ok
):
    name = b"\x07example\x03com\x00\x00\x01\x00\x01"
    for ask, good in (
        (net.resolver_query_answers, upstream_ok),
        (net.client_names_answer, names_ok),
    ):
        sock, thread, seen = _dns_server(rcode, reply=reply, txid_xor=txid_xor, answers=answers)
        try:
            port = sock.getsockname()[1]
            assert ask("127.0.0.1", port, "example.com", timeout_s=0.5) is good
            thread.join(2)
            assert seen[0].endswith(name)
        finally:
            sock.close()


def test_an_answer_from_memory_does_not_hide_a_silent_resolver():
    """dnsmasq keeps an answer for as long as it lives. The hang of 2026-12-21
    cleared itself in a minute and a half, inside that time."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.bind(("127.0.0.1", 0))
    sock.settimeout(5)
    port = sock.getsockname()[1]
    remembered = net._dns_question("example.com")
    asked = []

    def front():
        # Answers what it remembers. For anything else it would ask the
        # resolver behind it, which is silent, so it is silent too.
        for _ in range(3):
            data, addr = sock.recvfrom(512)
            asked.append(data[12:])
            if data[12:] == remembered:
                record = b"\xc0\x0c\x00\x01\x00\x01\x00\x00\x00\x3c\x00\x04\xc0\x00\x02\x01"
                sock.sendto(
                    data[:2] + b"\x81\x80\x00\x01\x00\x01\x00\x00\x00\x00" + data[12:] + record,
                    addr,
                )

    thread = threading.Thread(target=front, daemon=True)
    thread.start()
    try:
        # The fixed name reads as healthy here: why port 53 needs a new one.
        assert net.resolver_query_answers("127.0.0.1", port, "example.com", timeout_s=0.5) is True
        for _ in range(2):
            assert net.client_names_answer("127.0.0.1", port, "example.com", timeout_s=0.5) is False
        thread.join(2)
        assert len(set(asked)) == 3, "a name was asked twice"
    finally:
        sock.close()
