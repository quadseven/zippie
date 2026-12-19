"""The hub must bound concurrent connections and time out stalled sockets.

Without a connection limit and a per-connection socket timeout, a client that
opens TCP and sends nothing, stalls mid-header, or sends a partial POST body
keeps its worker thread and file descriptor indefinitely, risking exhaustion of
threads, descriptors, and the hub pod's 192Mi memory limit.

These tests use real loopback sockets against `_HubHTTPServer` with small
monkeypatched limits and short timeouts so they finish in a few seconds.
"""

from __future__ import annotations

import json
import socket
import threading
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

import hub


def _start_hub(
    monkeypatch, request_timeout_s: float
) -> tuple[hub._HubHTTPServer, hub.Registry]:
    # raising=False so tests fail on behaviour if attributes were ever absent.
    monkeypatch.setattr(hub, "_REQUEST_TIMEOUT_S", request_timeout_s, raising=False)
    monkeypatch.setattr(hub, "_MAX_CONNECTIONS", 4, raising=False)
    reg = hub.Registry([])
    srv = hub._HubHTTPServer(("127.0.0.1", 0), hub.make_handler(reg, []))
    threading.Thread(
        target=srv.serve_forever,
        kwargs={"poll_interval": 0.01},
        daemon=True,
    ).start()
    return srv, reg


@pytest.fixture
def hub_port(monkeypatch):
    srv, reg = _start_hub(monkeypatch, request_timeout_s=0.08)
    try:
        yield srv.server_address[1], reg
    finally:
        srv.shutdown()
        srv.server_close()


@pytest.fixture
def hub_limit_server(monkeypatch):
    srv, _reg = _start_hub(monkeypatch, request_timeout_s=2.0)
    try:
        yield srv.server_address[1], srv
    finally:
        srv.shutdown()
        srv.server_close()


def _wait_for_slots_full(srv: hub._HubHTTPServer, timeout_s: float = 2.0) -> None:
    """Wait until all server connection slots are held."""
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        time.sleep(0.005)
        if not srv._slots.acquire(blocking=False):
            return
        srv._slots.release()
    pytest.fail("timed out waiting for server connection slots to fill")


def _connect(port: int) -> socket.socket:
    return socket.create_connection(("127.0.0.1", port), timeout=5.0)


def _closed_by_server(conn: socket.socket, within_s: float) -> bool:
    """True when the server closes `conn` within `within_s` seconds."""
    conn.settimeout(within_s)
    try:
        while True:
            data = conn.recv(4096)
            if not data:
                return True
    except TimeoutError:
        return False
    except OSError:
        # A connection reset also indicates the server closed the socket.
        return True


def _get(port: int, path: str) -> tuple[int, bytes]:
    url = f"http://127.0.0.1:{port}{path}"
    with urllib.request.urlopen(url, timeout=5.0) as resp:  # noqa: S310 - loopback test server
        return resp.status, resp.read()


def test_silent_client_is_disconnected(hub_port):
    port, _ = hub_port
    conn = _connect(port)
    try:
        assert _closed_by_server(conn, within_s=3.0), (
            "hub kept a connection open that never sent a request"
        )
    finally:
        conn.close()


def test_stalled_headers_client_is_disconnected(hub_port):
    port, _ = hub_port
    conn = _connect(port)
    try:
        conn.sendall(b"GET /api/nodes HTTP/1.1\r\nHost: localhost\r\n")
        assert _closed_by_server(conn, within_s=3.0), (
            "hub kept a connection open whose headers never finished"
        )
    finally:
        conn.close()


def test_partial_report_body_is_disconnected_without_registering(hub_port, monkeypatch):
    monkeypatch.setenv("ZIPPIE_HUB_TOKEN", "test-report-token")
    port, reg = hub_port
    conn = _connect(port)
    try:
        partial_post = (
            b"POST /api/report HTTP/1.1\r\n"
            b"Host: localhost\r\n"
            b"Authorization: Bearer test-report-token\r\n"
            b"Content-Type: application/json\r\n"
            b"Content-Length: 64\r\n"
            b"\r\n"
            b'{"name":"phone-1"'
        )
        conn.sendall(partial_post)
        assert _closed_by_server(conn, within_s=3.0), (
            "hub kept a connection open whose POST /api/report body stalled"
        )
    finally:
        conn.close()
    assert reg.snapshot() == []


def test_connections_past_limit_are_refused_and_threads_stay_bounded(hub_limit_server):
    port, srv = hub_limit_server
    threads_before = threading.active_count()
    held = [_connect(port) for _ in range(4)]
    extra = []
    try:
        # Let the accept loop hand the four held connections to their threads.
        _wait_for_slots_full(srv)
        extra = [_connect(port) for _ in range(6)]
        for conn in extra:
            assert _closed_by_server(conn, within_s=0.3), (
                "a connection past the limit was kept open"
            )
        # At most 4 worker threads plus 1 slack for a thread just exiting.
        assert threading.active_count() - threads_before <= 5
    finally:
        for conn in held + extra:
            conn.close()

    # Once held connections finish, /livez answers 200 ok again.
    deadline = time.monotonic() + 5.0
    while True:
        try:
            code, body = _get(port, "/livez")
            assert code == 200
            assert body == b"ok"
            break
        except OSError:
            if time.monotonic() > deadline:
                raise
            time.sleep(0.01)


def test_refusals_are_logged_once_with_rate_limit(hub_limit_server, caplog):
    port, srv = hub_limit_server
    held = [_connect(port) for _ in range(4)]
    extra = []
    try:
        _wait_for_slots_full(srv)
        with caplog.at_level("WARNING", logger="zippie.hub"):
            extra = [_connect(port) for _ in range(5)]
            for conn in extra:
                assert _closed_by_server(conn, within_s=0.3)
        warnings = [r for r in caplog.records if "its limit" in r.getMessage()]
        assert len(warnings) == 1, [r.getMessage() for r in warnings]
    finally:
        for conn in held + extra:
            conn.close()


def test_slot_released_when_process_request_raises(monkeypatch):
    reg = hub.Registry([])
    srv = hub._HubHTTPServer(
        ("127.0.0.1", 0), hub.make_handler(reg, []), max_connections=1
    )
    try:

        def _boom(self, request, client_address):
            raise RuntimeError("thread spawn failed")

        monkeypatch.setattr(hub.ThreadingHTTPServer, "process_request", _boom)
        with pytest.raises(RuntimeError, match="thread spawn failed"):
            srv.process_request(object(), ("127.0.0.1", 12345))
        # The single slot must have been released on error.
        assert srv._slots.acquire(blocking=False) is True
        srv._slots.release()
    finally:
        srv.server_close()


def test_ordinary_requests_and_livez_work_under_limit(hub_port):
    port, _ = hub_port
    for _ in range(10):
        code, body = _get(port, "/livez")
        assert code == 200
        assert body == b"ok"
    code, body = _get(port, "/api/nodes")
    assert code == 200
    assert json.loads(body) == {"nodes": []}


def test_slow_upstream_proxy_not_cut_short_by_client_timeout(monkeypatch):
    """Handler.timeout bounds client socket ops, not upstream router polls."""
    monkeypatch.setattr(hub, "_REQUEST_TIMEOUT_S", 0.06, raising=False)
    monkeypatch.setattr(hub, "_MAX_CONNECTIONS", 4, raising=False)
    monkeypatch.setattr(hub, "LIVE_MIN_INTERVAL_S", 0.0)

    class _SlowRouter(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):  # noqa: A003
            pass

        def do_GET(self):  # noqa: N802
            time.sleep(0.15)
            payload = b'{"series":[1,2,3]}'
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

    upstream = HTTPServer(("127.0.0.1", 0), _SlowRouter)
    threading.Thread(
        target=upstream.serve_forever,
        kwargs={"poll_interval": 0.01},
        daemon=True,
    ).start()
    routers = [
        {
            "name": "primary",
            "status_url": f"http://127.0.0.1:{upstream.server_address[1]}/api/status",
        }
    ]
    reg = hub.Registry(routers)
    srv = hub._HubHTTPServer(("127.0.0.1", 0), hub.make_handler(reg, routers))
    threading.Thread(
        target=srv.serve_forever,
        kwargs={"poll_interval": 0.01},
        daemon=True,
    ).start()
    try:
        code, body = _get(srv.server_address[1], "/api/series")
        assert code == 200
        assert json.loads(body) == {"series": [1, 2, 3]}
    finally:
        srv.shutdown()
        srv.server_close()
        upstream.shutdown()
        upstream.server_close()


def test_deployed_hub_copy_matches_canonical():
    root = Path(__file__).resolve().parents[2]
    canonical = (root / "hub" / "hub.py").read_bytes()
    deployed = (
        root / "deploy" / "oke" / "zippie-hub" / "hub-app" / "hub.py"
    ).read_bytes()
    assert deployed == canonical
