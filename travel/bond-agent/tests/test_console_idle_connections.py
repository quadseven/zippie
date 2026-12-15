"""The console must not keep a connection, or a thread, for a client that says nothing.

The console runs inside the bond agent process, so every connection it holds
is a file descriptor and a thread taken from the process that also opens the
leg sockets and runs `ip`, `wg` and `tc`. Before this test the plain HTTP
listener had no read timeout and no limit on connections: a client on the LAN
that opened TCP and sent nothing kept its connection and its handler thread
for as long as it liked, and enough of them used up the agent's descriptors.

These tests use real sockets against a real listener, with the timeout and the
limit made small, so they finish in a few seconds.
"""

from __future__ import annotations

from contextlib import contextmanager
import json
import socket
import ssl
import threading
import time
import urllib.parse
import urllib.request
from pathlib import Path

import pytest

from zippie import console as console_module
from zippie.agent import BondAgent
from zippie.config import parse_config


FIXTURES = Path(__file__).parent / "fixtures"


def _agent(tmp_path, *, tls: bool = False) -> BondAgent:
    agent = {
        "private_key": "cGtleQ==",
        "state_dir": str(tmp_path),
        "run_dir": str(tmp_path / "run"),
        "dashboard_host": "127.0.0.1",
        "dashboard_port": 0,
    }
    if tls:
        agent.update(
            {
                "dashboard_tls_port": 0,
                "dashboard_tls_cert": str(FIXTURES / "console-test.crt"),
                "dashboard_tls_key": str(FIXTURES / "console-test.key"),
            }
        )
    return BondAgent(
        parse_config(
            {
                "agent": agent,
                "home": {
                    "endpoint": "home.example:51900",
                    "server_public_key": "c2VydmVy",
                    "address_cidr": "192.0.2.10/24",
                    "ports": [51900],
                },
                "policy": {"datapath": "packet", "transport_port": 51830},
                "paths": [{"name": "att", "interface": "eth0"}],
            }
        )
    )


@contextmanager
def _running_console(tmp_path, monkeypatch, *, request_timeout_s: float):
    # raising=False so that, without the fix, these tests fail on behaviour
    # (the connection stays open) rather than on a missing attribute.
    monkeypatch.setattr(console_module, "_REQUEST_TIMEOUT_S", request_timeout_s, raising=False)
    monkeypatch.setattr(console_module, "_MAX_CONNECTIONS", 4, raising=False)
    agent = _agent(tmp_path)
    agent.start_dashboard()
    try:
        yield agent
    finally:
        agent.stop_dashboard()


@pytest.fixture
def console_port(tmp_path, monkeypatch):
    with _running_console(tmp_path, monkeypatch, request_timeout_s=0.05) as agent:
        yield agent._http.server_address[1]


@pytest.fixture
def bounded_console(tmp_path, monkeypatch):
    with _running_console(tmp_path, monkeypatch, request_timeout_s=2.0) as agent:
        yield agent


def _wait_until_slots_full(agent: BondAgent, *, timeout_s: float = 2.0) -> None:
    deadline = time.monotonic() + timeout_s
    while agent._http._slots._value > 0:
        if time.monotonic() >= deadline:
            raise AssertionError(
                f"console slots did not fill within {timeout_s}s "
                f"(remaining={agent._http._slots._value})"
            )
        time.sleep(0.005)


def _connect(port: int) -> socket.socket:
    conn = socket.create_connection(("127.0.0.1", port), timeout=5)
    return conn


def _closed_by_server(conn: socket.socket, within_s: float) -> bool:
    """True when the server closes `conn` within `within_s` seconds."""
    conn.settimeout(within_s)
    try:
        while True:
            data = conn.recv(4096)
            if not data:
                return True
    except socket.timeout:
        return False
    except OSError:
        # A reset is the server closing it too.
        return True


def _status(port: int) -> int:
    url = f"http://127.0.0.1:{port}/api/status"
    assert urllib.parse.urlsplit(url).scheme == "http"
    with urllib.request.urlopen(url, timeout=5) as response:  # noqa: S310
        json.loads(response.read())
        return response.status


def test_a_silent_client_is_disconnected(console_port):
    conn = _connect(console_port)
    try:
        assert _closed_by_server(conn, within_s=3.0), (
            "the console kept a connection that never sent a request"
        )
    finally:
        conn.close()


def test_a_client_that_stops_mid_request_is_disconnected(console_port):
    conn = _connect(console_port)
    try:
        conn.sendall(b"POST /api/legs/announce HTTP/1.1\r\nHost: x\r\n")
        assert _closed_by_server(conn, within_s=3.0), (
            "the console kept a connection whose request never finished"
        )
    finally:
        conn.close()


def test_connections_past_the_limit_are_refused_and_threads_stay_bounded(bounded_console):
    port = bounded_console._http.server_address[1]
    threads_before = threading.active_count()
    held = [_connect(port) for _ in range(4)]
    extra = []
    try:
        # Wait until the accept loop has handed all four held connections to
        # their threads before the extra ones arrive.
        _wait_until_slots_full(bounded_console)
        extra = [_connect(port) for _ in range(6)]
        for conn in extra:
            assert _closed_by_server(conn, within_s=0.3), (
                "a connection past the limit was kept open"
            )
        # The listener spends one thread per held connection, and none on a
        # refused one. Allow a little for threads that are just exiting.
        assert threading.active_count() - threads_before <= 4 + 1
    finally:
        for conn in held + extra:
            conn.close()

    # Once the held connections close, the console answers again.
    deadline = time.monotonic() + 5
    while True:
        try:
            assert _status(port) == 200
            break
        except OSError:
            if time.monotonic() > deadline:
                raise
            time.sleep(0.01)


def test_ordinary_requests_still_work_under_the_limit(bounded_console):
    port = bounded_console._http.server_address[1]
    for _ in range(10):
        assert _status(port) == 200


def test_refusals_are_logged_once_with_a_count(bounded_console, caplog):
    port = bounded_console._http.server_address[1]
    held = [_connect(port) for _ in range(4)]
    extra = []
    try:
        _wait_until_slots_full(bounded_console)
        with caplog.at_level("WARNING", logger="zippie.console"):
            extra = [_connect(port) for _ in range(5)]
            for conn in extra:
                assert _closed_by_server(conn, within_s=0.3)
        warnings = [r for r in caplog.records if "its limit" in r.getMessage()]
        assert len(warnings) == 1, [r.getMessage() for r in warnings]
    finally:
        for conn in held + extra:
            conn.close()


def test_failed_tls_handshakes_give_their_connection_slot_back(tmp_path, monkeypatch):
    """A failed handshake must free its slot, or a few of them close the listener."""
    monkeypatch.setattr(console_module, "_REQUEST_TIMEOUT_S", 0.5, raising=False)
    monkeypatch.setattr(console_module, "_MAX_CONNECTIONS", 2, raising=False)
    agent = _agent(tmp_path, tls=True)
    agent.start_dashboard()
    try:
        port = agent._https.server_address[1]
        for _ in range(6):
            conn = _connect(port)
            conn.sendall(b"this is not a ClientHello\r\n\r\n")
            assert _closed_by_server(conn, within_s=3.0)
            conn.close()
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        context.check_hostname = False
        context.verify_mode = ssl.CERT_NONE
        context.minimum_version = ssl.TLSVersion.TLSv1_2
        deadline = time.monotonic() + 5
        while True:
            try:
                with socket.create_connection(("127.0.0.1", port), timeout=5) as raw:
                    with context.wrap_socket(raw) as tls:
                        tls.sendall(b"GET /api/status HTTP/1.0\r\n\r\n")
                        assert tls.recv(64).startswith(b"HTTP/1.0 200")
                break
            except (OSError, AssertionError):
                if time.monotonic() > deadline:
                    raise
                time.sleep(0.01)
    finally:
        agent.stop_dashboard()
