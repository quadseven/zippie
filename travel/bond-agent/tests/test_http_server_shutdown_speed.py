"""Regression tests for fast local HTTP server shutdown in pytest."""

from __future__ import annotations

import socket
import socketserver
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest


class _QuietHandler(BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        self.send_response(200)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def log_message(self, format: str, *args: object) -> None:
        return


def _start_server(
    *args: float,
    **kwargs: float,
) -> tuple[ThreadingHTTPServer, threading.Thread]:
    server = ThreadingHTTPServer(("127.0.0.1", 0), _QuietHandler)
    thread = threading.Thread(
        target=server.serve_forever,
        args=args,
        kwargs=kwargs,
        daemon=True,
    )
    thread.start()
    port = server.server_address[1]
    with socket.create_connection(("127.0.0.1", port), timeout=2.0) as conn:
        conn.sendall(b"GET / HTTP/1.1\r\nHost: 127.0.0.1\r\nConnection: close\r\n\r\n")
        conn.recv(1024)
    # Give serve_forever a moment to re-enter its select() poll loop after dispatching.
    time.sleep(0.01)
    return server, thread


def _measure_shutdown(server: ThreadingHTTPServer, thread: threading.Thread) -> float:
    try:
        start = time.monotonic()
        server.shutdown()
        return time.monotonic() - start
    finally:
        server.server_close()
        thread.join(timeout=2.0)


def test_threading_http_server_shutdown_completes_well_below_half_second() -> None:
    """Default serve_forever() teardown must finish well below Python's 0.5s poll interval."""
    server, thread = _start_server()
    elapsed = _measure_shutdown(server, thread)
    assert elapsed < 0.25, f"ThreadingHTTPServer.shutdown() took {elapsed:.3f}s (expected < 0.25s)"


def _capture_poll_interval(
    monkeypatch: pytest.MonkeyPatch,
    *args: float,
    **kwargs: float,
) -> list[float | None]:
    recorded: list[float | None] = []
    server = ThreadingHTTPServer(("127.0.0.1", 0), _QuietHandler)

    class _SpySelector:
        def __enter__(self) -> _SpySelector:
            return self

        def __exit__(self, *exc: object) -> None:
            return None

        def register(self, fileobj: object, events: int) -> None:
            return None

        def select(self, timeout: float | None = None) -> list[object]:
            recorded.append(timeout)
            # Exit serve_forever immediately on the first tick without sleeping.
            server._BaseServer__shutdown_request = True
            return []

    monkeypatch.setattr(socketserver, "_ServerSelector", _SpySelector)
    try:
        server.serve_forever(*args, **kwargs)
    finally:
        server.server_close()
    return recorded


def test_explicit_positional_poll_interval_is_preserved(monkeypatch: pytest.MonkeyPatch) -> None:
    """Callers passing an explicit positional poll_interval must keep that interval."""
    recorded = _capture_poll_interval(monkeypatch, 0.25)
    assert recorded == [0.25], (
        f"explicit positional poll_interval=0.25 was not preserved (recorded {recorded!r})"
    )


def test_explicit_keyword_poll_interval_is_preserved(monkeypatch: pytest.MonkeyPatch) -> None:
    """Callers passing an explicit keyword poll_interval must keep that interval."""
    recorded = _capture_poll_interval(monkeypatch, poll_interval=0.25)
    assert recorded == [0.25], (
        f"explicit keyword poll_interval=0.25 was not preserved (recorded {recorded!r})"
    )
