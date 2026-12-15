"""Regression tests for hub /api/series caching, coalescing, and upstream gzip."""

from __future__ import annotations

import gzip
import http.client
import json
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

import pytest

import hub


def _get(hostport: str, path: str, headers: dict[str, str] | None = None):
    conn = http.client.HTTPConnection(hostport, timeout=15)
    try:
        conn.request("GET", path, headers=headers or {})
        resp = conn.getresponse()
        return resp.status, {k.lower(): v for k, v in resp.getheaders()}, resp.read()
    finally:
        conn.close()


def _decode(body: bytes, headers: dict[str, str]) -> dict:
    if headers.get("content-encoding") == "gzip":
        body = gzip.decompress(body)
    return json.loads(body)


class _SeriesRouterHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):  # noqa: A003
        pass

    def _send_json(self, payload: dict) -> None:
        raw = json.dumps(payload).encode()
        offered = (self.headers.get("Accept-Encoding") or "").lower()
        use_gzip = "gzip" in offered
        body = gzip.compress(raw, mtime=0) if use_gzip else raw
        self.server.wire_bytes.append(len(body))
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        if use_gzip:
            self.send_header("Content-Encoding", "gzip")
            self.send_header("Vary", "Accept-Encoding")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):  # noqa: N802
        srv = self.server
        with srv.lock:
            srv.hits.append(self.path)
            srv.accept_encodings.append(self.headers.get("Accept-Encoding"))
        if srv.delay_s:
            time.sleep(srv.delay_s)
        if srv.corrupt_gzip:
            raw = b"not-valid-gzip"
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Encoding", "gzip")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)
            return
        if srv.fail_next:
            self.send_error(500)
            return
        parsed = urlparse(self.path)
        if parsed.path == "/api/status":
            return self._send_json({"mode": "route", "primary": "wan0", "paths": []})
        if parsed.path == "/api/series":
            return self._handle_series(parsed.query)
        self.send_error(404)

    def _handle_series(self, query: str) -> None:
        srv = self.server
        since_raw = (parse_qs(query or "").get("since") or [None])[0]
        if since_raw is not None and srv.override_inc is not None:
            return self._send_json(srv.override_inc)
        with srv.lock:
            pts = list(srv.points)
            cap = srv.capacity
            downsampled = srv.downsampled
        if since_raw is not None:
            since_ms = int(since_raw)
            pts = [p for p in pts if p["t"] > since_ms]
            downsampled = False
        self._send_json(
            {
                "points": pts,
                "count": len(pts),
                "capacity": cap,
                "downsampled": downsampled,
            }
        )


class _SeriesRouter(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, points: list[dict], capacity: int = 720):
        self.lock = threading.Lock()
        self.points = list(points)
        self.capacity = capacity
        self.downsampled = False
        self.hits: list[str] = []
        self.accept_encodings: list[str | None] = []
        self.wire_bytes: list[int] = []
        self.delay_s = 0.0
        self.fail_next = False
        self.corrupt_gzip = False
        self.override_inc: dict | None = None
        super().__init__(("127.0.0.1", 0), _SeriesRouterHandler)

    @property
    def config(self) -> dict:
        return {
            "name": "travel-router",
            "label": "travel router",
            "status_url": f"http://127.0.0.1:{self.server_address[1]}/api/status",
        }


@pytest.fixture
def series_env():
    started: list[ThreadingHTTPServer] = []

    def start(points: list[dict] | None = None, capacity: int = 720):
        pts = (
            points
            if points is not None
            else [
                {"t": 1000, "paths": {"wan0": {"tx_bps": 10}}},
                {"t": 2000, "paths": {"wan0": {"tx_bps": 20}}},
                {"t": 3000, "paths": {"wan0": {"tx_bps": 30}}},
            ]
        )
        router = _SeriesRouter(pts, capacity=capacity)
        threading.Thread(
            target=router.serve_forever,
            kwargs={"poll_interval": 0.01},
            daemon=True,
        ).start()
        started.append(router)

        routers = [router.config]
        reg = hub.Registry(routers)
        srv = ThreadingHTTPServer(("127.0.0.1", 0), hub.make_handler(reg, routers))
        srv.daemon_threads = True
        threading.Thread(
            target=srv.serve_forever,
            kwargs={"poll_interval": 0.01},
            daemon=True,
        ).start()
        started.append(srv)
        return f"127.0.0.1:{srv.server_address[1]}", router, reg

    try:
        yield start
    finally:
        for srv in reversed(started):
            srv.shutdown()
            srv.server_close()


def test_concurrent_cache_misses_coalesce_into_single_upstream_fetch(series_env):
    hostport, router, _ = series_env()
    router.delay_s = 0.2

    with ThreadPoolExecutor(max_workers=8) as pool:
        futs = [pool.submit(_get, hostport, "/api/series") for _ in range(8)]
        results = [f.result() for f in futs]

    assert [r[0] for r in results] == [200] * 8
    assert router.hits == ["/api/series"]
    for _code, headers, body in results:
        payload = _decode(body, headers)
        assert payload["count"] == 3
        assert payload["capacity"] == 720
        assert payload["downsampled"] is False
        assert [p["t"] for p in payload["points"]] == [1000, 2000, 3000]


def test_fresh_cache_hits_avoid_upstream_within_ttl(series_env):
    hostport, router, _ = series_env()
    router.delay_s = 0.15

    code1, headers1, body1 = _get(hostport, "/api/series")
    assert code1 == 200
    assert _decode(body1, headers1)["count"] == 3
    assert len(router.hits) == 1

    t0 = time.monotonic()
    for _ in range(5):
        code, headers, body = _get(hostport, "/api/series")
        assert code == 200
        assert _decode(body, headers)["count"] == 3
    elapsed = time.monotonic() - t0

    assert len(router.hits) == 1
    assert elapsed < 0.1


def test_local_since_filtering_preserves_schema_with_zero_upstream_hits(series_env):
    hostport, router, _ = series_env()
    router.downsampled = True

    code, _, _ = _get(hostport, "/api/series")
    assert code == 200
    assert len(router.hits) == 1

    c_mid, h_mid, b_mid = _get(hostport, "/api/series?since=1500")
    assert c_mid == 200
    assert _decode(b_mid, h_mid) == {
        "points": [
            {"t": 2000, "paths": {"wan0": {"tx_bps": 20}}},
            {"t": 3000, "paths": {"wan0": {"tx_bps": 30}}},
        ],
        "count": 2,
        "capacity": 720,
        "downsampled": True,
    }

    c_end, h_end, b_end = _get(hostport, "/api/series?since=3000")
    assert c_end == 200
    assert _decode(b_end, h_end) == {
        "points": [],
        "count": 0,
        "capacity": 720,
        "downsampled": True,
    }
    assert len(router.hits) == 1


def test_ttl_expiry_refreshes_incrementally_and_merges_within_capacity(
    series_env, monkeypatch
):
    monkeypatch.setattr(hub, "SERIES_CACHE_TTL_S", 0.05)
    hostport, router, _ = series_env(capacity=4)

    code1, headers1, body1 = _get(hostport, "/api/series")
    assert code1 == 200
    assert [p["t"] for p in _decode(body1, headers1)["points"]] == [1000, 2000, 3000]

    with router.lock:
        router.points.append({"t": 4000, "paths": {"wan0": {"tx_bps": 40}}})
        router.points.append({"t": 5000, "paths": {"wan0": {"tx_bps": 50}}})

    time.sleep(0.08)
    code2, headers2, body2 = _get(hostport, "/api/series")
    assert code2 == 200
    payload = _decode(body2, headers2)
    assert router.hits == ["/api/series", "/api/series?since=3000"]
    assert [p["t"] for p in payload["points"]] == [2000, 3000, 4000, 5000]
    assert payload["count"] == 4
    assert payload["capacity"] == 4


def test_ttl_expiry_falls_back_to_full_fetch_on_empty_stale_window(
    series_env, monkeypatch
):
    monkeypatch.setattr(hub, "SERIES_CACHE_TTL_S", 0.05)
    hostport, router, _ = series_env()

    assert _get(hostport, "/api/series")[0] == 200
    # Simulate router restart with a shorter store and no points > 3000.
    with router.lock:
        router.points = [{"t": 500, "paths": {"wan0": {"tx_bps": 5}}}]

    time.sleep(0.08)
    code, headers, body = _get(hostport, "/api/series")
    assert code == 200
    assert router.hits == ["/api/series", "/api/series?since=3000", "/api/series"]
    payload = _decode(body, headers)
    assert [p["t"] for p in payload["points"]] == [500]
    assert payload["count"] == 1


def test_ttl_expiry_falls_back_to_full_fetch_on_non_monotonic_restart(
    series_env, monkeypatch
):
    monkeypatch.setattr(hub, "SERIES_CACHE_TTL_S", 0.05)
    hostport, router, _ = series_env()

    assert _get(hostport, "/api/series")[0] == 200
    router.override_inc = {
        "points": [{"t": 100, "paths": {"wan0": {"tx_bps": 1}}}],
        "count": 1,
        "capacity": 720,
        "downsampled": False,
    }
    with router.lock:
        router.points = [
            {"t": 100, "paths": {"wan0": {"tx_bps": 1}}},
            {"t": 200, "paths": {"wan0": {"tx_bps": 2}}},
        ]

    time.sleep(0.08)
    code, headers, body = _get(hostport, "/api/series")
    assert code == 200
    assert router.hits == ["/api/series", "/api/series?since=3000", "/api/series"]
    assert [p["t"] for p in _decode(body, headers)["points"]] == [100, 200]


def test_unconditional_upstream_gzip_and_plain_decompression_on_live_proxy(
    series_env, monkeypatch
):
    monkeypatch.setenv("ZIPPIE_HUB_TOKEN", "bench-token")
    hostport, router, _ = series_env()
    auth = {"Authorization": "Bearer bench-token"}

    # Non-gzip client on /api/series?live=1 and /api/status?live=1
    for path in ("/api/series?live=1", "/api/status?live=1"):
        code, headers, body = _get(hostport, path, headers=auth)
        assert code == 200
        assert "content-encoding" not in headers
        assert isinstance(json.loads(body), dict)

    # Gzip-capable client on /api/series?live=1
    code_gz, headers_gz, body_gz = _get(
        hostport,
        "/api/series?live=1",
        headers={"Authorization": "Bearer bench-token", "Accept-Encoding": "gzip"},
    )
    assert code_gz == 200
    assert headers_gz.get("content-encoding") == "gzip"
    assert headers_gz.get("vary") == "Accept-Encoding"
    assert json.loads(gzip.decompress(body_gz))["count"] == 3

    assert router.accept_encodings == ["gzip", "gzip", "gzip"]


def test_live_proxy_corrupt_gzip_for_plain_client_returns_502(series_env, monkeypatch):
    monkeypatch.setenv("ZIPPIE_HUB_TOKEN", "bench-token")
    hostport, router, _ = series_env()
    router.corrupt_gzip = True

    code, _, body = _get(
        hostport,
        "/api/status?live=1",
        headers={"Authorization": "Bearer bench-token"},
    )
    assert code == 502
    assert json.loads(body) == {"error": "router not answering"}


def test_router_failure_after_ttl_evicts_stale_cache_and_returns_502(
    series_env, monkeypatch
):
    monkeypatch.setattr(hub, "SERIES_CACHE_TTL_S", 0.05)
    hostport, router, _ = series_env()

    assert _get(hostport, "/api/series")[0] == 200
    router.fail_next = True
    time.sleep(0.08)

    with ThreadPoolExecutor(max_workers=4) as pool:
        futs = [pool.submit(_get, hostport, "/api/series") for _ in range(4)]
        results = [f.result() for f in futs]

    for code, _, body in results:
        assert code == 502
        payload = json.loads(body)
        assert payload == {"error": "router not answering"}
        assert "points" not in payload


@pytest.mark.parametrize(
    "bad_url",
    [
        "file:///etc/passwd",
        "ftp://router/api/series",
        "gopher://router/api/series",
        "",
        "/api/series",
        "http:///api/series",
    ],
)
def test_http_get_router_rejects_non_http_schemes_without_connecting(
    monkeypatch, bad_url
):
    connected: list[tuple] = []

    def forbid_conn(*args, **kwargs):
        connected.append((args, kwargs))
        raise AssertionError("connection should not be attempted for invalid URL")

    monkeypatch.setattr(hub.http.client, "HTTPConnection", forbid_conn)
    monkeypatch.setattr(hub.http.client, "HTTPSConnection", forbid_conn)

    with pytest.raises(ValueError):
        hub._http_get_router(bad_url, timeout=1.0)
    assert connected == []


@pytest.mark.parametrize(
    "bad_url",
    [
        "file:///etc/passwd",
        "ftp://router/api/series",
        "custom://router/api/series",
        "",
    ],
)
def test_series_cache_rejects_non_http_scheme_with_502(monkeypatch, bad_url):
    connected: list[tuple] = []

    def forbid_conn(*args, **kwargs):
        connected.append((args, kwargs))
        raise AssertionError("connection should not be attempted for invalid URL")

    monkeypatch.setattr(hub.http.client, "HTTPConnection", forbid_conn)
    monkeypatch.setattr(hub.http.client, "HTTPSConnection", forbid_conn)

    cache = hub.SeriesCache()
    status, snapshot, err_body = cache.get_or_fetch("r1", bad_url)
    assert status == 502
    assert snapshot is None
    assert json.loads(err_body) == {"error": "router not answering"}
    assert connected == []
