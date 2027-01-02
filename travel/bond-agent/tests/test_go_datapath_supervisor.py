"""Keeping the Go engine alive, and giving the bond back when that fails (#733).

These run the real program and hurt it for real: killed, frozen, missing, too
large, and orphaned by an agent that was itself killed.
"""

from __future__ import annotations

import json
import logging
import os
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest
from go_engine import free_port, go_binary, socket_path  # noqa: F401
from test_datapath_contract import FarEnd, attach, data, far, wait_for, wireguard  # noqa: F401

from zippie.agent import BondAgent
from zippie.config import parse_config
from zippie.datapath_port import make_datapath
from zippie.go_datapath import DEFAULT_BINARY, GoEngine

LOGGER = "zippie.go_datapath"


@pytest.fixture()
def start(go_binary, socket_path):  # noqa: F811
    running = []

    def _start(**overrides):
        settings = {
            "socket_path": socket_path,
            "binary": go_binary,
            "poll_s": 0.05,
            "call_timeout_s": 0.2,
            "restart_delay_s": 0.05,
            **overrides,
        }
        port = free_port()
        bond = make_datapath("go", ("127.0.0.1", port), go_engine=GoEngine(**settings))
        bond.port = port
        thread = threading.Thread(target=bond.run, daemon=True)
        thread.start()
        running.append((bond, thread))
        return bond

    yield _start
    for bond, thread in running:
        bond.close()
        thread.join(timeout=5)
        assert not thread.is_alive()


def pid_of(bond):
    proc = bond._proc
    return proc.pid if proc is not None and proc.poll() is None else None


def alive(pid):
    """Whether the process runs. A zombie, not yet reaped, does not."""
    try:
        stat = Path(f"/proc/{pid}/stat").read_text(encoding="ascii")
    except FileNotFoundError:
        return False
    return stat.rpartition(")")[2].split()[0] != "Z"


def next_pid(bond, old):
    wait_for("another engine process", lambda: pid_of(bond) not in (None, old))
    return pid_of(bond)


def carries(bond, end, tag):
    """A packet from WireGuard reaches the far end. Resent, because the engine
    may be between two lives when the first one goes in."""

    def one():
        with wireguard(bond) as wg:
            try:
                wg.send(data(tag=tag))
            except ConnectionRefusedError:
                return False
        return data(tag=tag) in end.payloads

    wait_for(f"packet {tag} at the far end", one)


def test_a_killed_engine_is_restarted_with_its_links(start, far):  # noqa: F811
    bond = start()
    attach(bond, far, weight=70)
    carries(bond, far, 1)
    old = pid_of(bond)

    os.kill(old, signal.SIGKILL)

    next_pid(bond, old)
    # Nobody adds the leg again: the adapter does, because the agent believes
    # it is still attached.
    carries(bond, far, 2)
    assert bond.engine == "go"


def test_a_frozen_engine_is_replaced(start, far):  # noqa: F811
    bond = start()
    attach(bond, far)
    old = pid_of(bond)

    os.kill(old, signal.SIGSTOP)

    next_pid(bond, old)
    assert not alive(old)
    carries(bond, far, 3)


def test_repeated_failures_fall_back_to_python_with_one_line(start, far, caplog):  # noqa: F811
    caplog.set_level(logging.WARNING, logger=LOGGER)
    bond = start()
    attach(bond, far)
    pid = None
    for _ in range(3):
        pid = next_pid(bond, pid)
        os.kill(pid, signal.SIGKILL)

    wait_for("the fall back", lambda: bond.engine == "python")

    lines = [r.getMessage() for r in caplog.records if "Python datapath carries" in r.getMessage()]
    assert len(lines) == 1
    assert "failed 3 time(s)" in lines[0]
    carries(bond, far, 4)
    bond.send_keepalives()
    wait_for("the leg to answer Python", lambda: bond.link_rtt_ms(1) is not None)
    assert bond.stats_dict()["links"] == 1
    assert pid_of(bond) is None


def test_a_held_leg_stays_held_through_the_fall_back(start, far):  # noqa: F811
    bond = start(max_failures=1)
    attach(bond, far)
    bond.set_link_weight(1, 0)
    bond.set_link_health(1, False)
    os.kill(pid_of(bond), signal.SIGKILL)
    wait_for("the fall back", lambda: bond.engine == "python")
    path = bond._python.transport.scheduler._paths[1]
    assert (path.weight, path.healthy) == (0, False)


@pytest.mark.parametrize("kind", ["missing", "not executable", "exits"])
def test_an_engine_that_cannot_run_leaves_python_carrying(start, far, tmp_path, kind):  # noqa: F811
    binary = tmp_path / "engine"
    if kind != "missing":
        binary.write_text("#!/bin/sh\nexit 3\n", encoding="ascii")
        binary.chmod(0o755 if kind == "exits" else 0o644)
    bond = start(binary=binary)
    wait_for("the fall back", lambda: bond.engine == "python")
    attach(bond, far)
    carries(bond, far, 5)


@pytest.mark.parametrize(
    "answer",
    [
        {"ok": True},
        {"ok": True, "stats": {}, "legs": {"1": {"linked": True}}},
        {"ok": True, "stats": {}, "legs": []},
    ],
)
def test_an_engine_whose_answers_make_no_sense_is_a_failed_one(
    start,
    far,  # noqa: F811
    tmp_path,
    answer,
    caplog,
):
    """Not a crash of the thread that watches it, which would end the bond."""
    line = json.dumps(answer).encode() + b"\n"
    binary = tmp_path / "engine"
    binary.write_text(
        f"""#!{sys.executable}
import socket, sys
path = next(a.partition("=")[2] for a in sys.argv if a.startswith("-control-socket="))
server = socket.socket(socket.AF_UNIX)
server.bind(path)
server.listen()
import threading
def serve(conn):
    for _ in conn.makefile("rb"):
        conn.sendall({line!r})
while True:
    threading.Thread(target=serve, args=(server.accept()[0],), daemon=True).start()
""",
        encoding="ascii",
    )
    binary.chmod(0o755)
    caplog.set_level(logging.WARNING, logger=LOGGER)
    # Retry counting is pinned in test_repeated_failures_fall_back_to_python_with_one_line;
    # max_failures=1 exercises the same malformed-reply rejection and fallback without 3x start waits.
    bond = start(binary=binary, start_timeout_s=0.3, max_failures=1)
    wait_for("the fall back", lambda: bond.engine == "python", timeout=20)
    assert "lacks what the agent needs" in caplog.text
    attach(bond, far)
    carries(bond, far, 6)


def test_an_engine_over_its_memory_limit_is_stopped(start, caplog):
    caplog.set_level(logging.WARNING, logger=LOGGER)
    # Any Go program is resident at more than 1 MiB.
    bond = start(max_rss_mib=1, max_failures=1)
    wait_for("the fall back", lambda: bond.engine == "python")
    assert "over the limit of 1" in caplog.text


def test_the_default_limits_fit_the_router():
    """About 150 MB is free there, for the engine and everything else."""
    engine = GoEngine(socket_path=Path("unused"))
    assert engine.memory_limit_mib < engine.max_rss_mib <= 64


def test_start_restart_and_stop_leave_one_engine_and_then_none(start, socket_path, far):  # noqa: F811
    first = start()
    attach(first, far)
    old = pid_of(first)
    first.close()
    assert not alive(old)
    assert not socket_path.exists()

    second = start()
    attach(second, far)
    new = pid_of(second)
    assert new != old and alive(new)
    second.close()
    assert not alive(new)
    assert not socket_path.exists()
    # Closed means closed: no late restart.
    time.sleep(0.3)
    assert pid_of(second) is None


def test_a_killed_agent_strands_no_engine(start, go_binary, socket_path, far):  # noqa: F811
    port = free_port()
    agent = subprocess.Popen(
        [
            sys.executable,
            "-c",
            "import sys, threading, time\n"
            "from pathlib import Path\n"
            "from zippie.datapath_port import make_datapath\n"
            "from zippie.go_datapath import GoEngine\n"
            "engine = GoEngine(socket_path=Path(sys.argv[1]), binary=Path(sys.argv[2]))\n"
            "bond = make_datapath('go', ('127.0.0.1', int(sys.argv[3])), go_engine=engine)\n"
            "threading.Thread(target=bond.run, daemon=True).start()\n"
            "while not bond._up:\n"
            "    time.sleep(0.01)\n"
            "print(bond._proc.pid, flush=True)\n"
            "time.sleep(60)\n",
            str(socket_path),
            str(go_binary),
            str(port),
        ],
        cwd=Path(__file__).resolve().parents[1],
        stdout=subprocess.PIPE,
    )
    try:
        pid = int(agent.stdout.readline())
        assert alive(pid)
    finally:
        agent.kill()
        agent.wait()
        agent.stdout.close()

    # The next agent starts at once, on the same socket.
    bond = start(max_failures=20)
    attach(bond, far)
    wait_for("the orphan to stop", lambda: not alive(pid))
    assert bond.engine == "go"


def test_roaming_is_refused():
    with pytest.raises(ValueError, match="transport_roam"):
        make_datapath(
            "go", ("127.0.0.1", 0), roam=True, go_engine=GoEngine(socket_path=Path("unused"))
        )


def _agent(tmp_path, **policy):
    return BondAgent(
        parse_config(
            {
                "agent": {"state_dir": str(tmp_path), "run_dir": str(tmp_path)},
                "home": {"endpoint": "home.example", "server_public_key": "k"},
                "policy": {"datapath": "packet", "transport_port": free_port(), **policy},
                "paths": [{"name": "eth", "interface": "eth0"}],
            }
        )
    )


def test_every_setting_reaches_the_engine(tmp_path):
    key = tmp_path / "bond.key"
    key.write_text("s" * 44, encoding="ascii")
    key.chmod(0o600)
    agent = _agent(
        tmp_path,
        datapath_impl="go",
        reorder_deadline_ms=300,
        max_reorder_deadline_ms=900,
        overtake_max_bytes=222,
        deliver_at_once_on_one_leg=True,
        takeover_after_ms=700,
        first_devices=["00:00:5e:00:53:01"],  # leak-guard-allow: RFC 7042 documentation MAC
        first_max_kbps=1500,
        duplicate_enabled=False,
        duplicate_max_bytes=111,
        duplicate_all=True,
        duplicate_fanout=3,
        adaptive_duplicate_loss_pct=25.0,
        auth_level="sign",
        auth_key_file=str(key),
        auth_peer_id=7,
    )
    agent.start_transport()
    argv = agent._transport._argv
    agent.stop_transport()
    assert argv == [
        str(DEFAULT_BINARY),
        "-role=travel",
        f"-control-socket={tmp_path / 'datapath.sock'}",
        f"-local-port={agent.config.policy.transport_port}",
        "-reorder-deadline=300ms",
        "-overtake-max-bytes=222",
        "-deliver-at-once-on-one-leg=true",
        "-first-max-kbps=1500",
        "-takeover-after=700ms",
        "-duplicate=false",
        "-duplicate-max-bytes=111",
        "-duplicate-all=true",
        "-duplicate-fanout=3",
        "-adaptive-duplicate-loss-pct=25.0",
        "-memory-limit-mib=32",
        "-stats-interval=0",
        "-exit-on-stdin-close",
        "-max-reorder-deadline=900ms",
        "-auth=sign",
        f"-auth-key-file={key}",
        "-auth-peer-id=7",
    ]


def test_the_status_document_names_the_engine_that_runs(tmp_path):
    """The package here holds no binary, so a configured "go" ends on Python."""
    assert not DEFAULT_BINARY.exists()
    agent = _agent(tmp_path, datapath_impl="go")
    assert agent.status_dict()["datapath_engine"] is None
    agent.start_transport()
    wait_for("the fall back", lambda: agent.status_dict()["datapath_engine"] == "python")
    agent.stop_transport()


def test_an_agent_that_stops_closes_its_datapath(tmp_path, monkeypatch):
    agent = _agent(tmp_path)
    closed = []
    for name in ("start_dashboard", "start_transport", "stop_dashboard", "loop_once"):
        monkeypatch.setattr(agent, name, lambda: None)
    monkeypatch.setattr("zippie.net.ensure_sysctl", lambda: None)
    monkeypatch.setattr(agent.addr_monitor, "start", lambda: None)
    monkeypatch.setattr(agent, "stop_transport", lambda: closed.append(True))
    agent.run(once=True)
    assert closed == [True]
