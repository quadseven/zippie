"""Regression tests for fast local HTTP server shutdown in pytest."""

from __future__ import annotations

import socket
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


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


def test_explicit_positional_poll_interval_is_preserved() -> None:
    """Callers passing an explicit positional poll_interval must keep that interval."""
    server, thread = _start_server(0.25)
    elapsed = _measure_shutdown(server, thread)
    assert elapsed >= 0.15, (
        f"explicit positional poll_interval=0.25 was not preserved (elapsed {elapsed:.3f}s)"
    )


def test_explicit_keyword_poll_interval_is_preserved() -> None:
    """Callers passing an explicit keyword poll_interval must keep that interval."""
    server, thread = _start_server(poll_interval=0.25)
    elapsed = _measure_shutdown(server, thread)
    assert elapsed >= 0.15, (
        f"explicit keyword poll_interval=0.25 was not preserved (elapsed {elapsed:.3f}s)"
    )
