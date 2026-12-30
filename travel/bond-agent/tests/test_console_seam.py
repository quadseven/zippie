"""The console reaches the agent only through a small seam (#374).

Two halves. The first drives the console through BondAgent.start_dashboard over
a real socket: these are characterization tests, written against the handler
while it still lived inside start_dashboard, and they must pass unchanged after
the move. The second stands the same handler up against a fake seam with no
BondAgent at all, which is the point of the split: console behaviour can now be
tested without building an agent.
"""

from __future__ import annotations

import json
import logging
import math
import threading
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from typing import Any

import pytest

from zippie import console
from zippie.agent import BondAgent
from zippie.config import parse_config
from zippie.dynamic import DynamicLegs
from zippie.pairing import PairingRequests

# A made-up phone address on the router's LAN. announce() only accepts a
# private host, so a documentation-range address would be refused.
PHONE_HOST = "10.99.0.2"  # leak-guard-allow


def _agent(tmp_path):
    return BondAgent(
        parse_config(
            {
                "agent": {
                    "private_key": "cGtleQ==",
                    "state_dir": str(tmp_path),
                    "run_dir": str(tmp_path / "run"),
                    "dashboard_host": "127.0.0.1",
                    "dashboard_port": 0,
                },
                "home": {
                    "endpoint": "home.example:51900",
                    "server_public_key": "c2VydmVy",
                    "address_cidr": "198.51.100.10/24",
                    "ports": [51900],
                },
                "policy": {"datapath": "packet", "transport_port": 51830, "mode": "aggregate"},
                "paths": [{"name": "att", "interface": "eth0", "tier": 1}],
            }
        )
    )


def _call(base: str, method: str, path: str, body: Any = None, token: str | None = None):
    data = (
        None if body is None else (body if isinstance(body, bytes) else json.dumps(body).encode())
    )
    req = urllib.request.Request(base + path, data=data, method=method)  # noqa: S310
    req.add_header("Content-Type", "application/json")
    if token is not None:
        req.add_header("Authorization", f"Bearer {token}")
    try:
        with urllib.request.urlopen(req, timeout=5) as r:  # noqa: S310
            return r.status, json.loads(r.read() or b"null")
    except urllib.error.HTTPError as exc:
        raw = exc.read()
        try:
            return exc.code, json.loads(raw)
        except ValueError:
            return exc.code, None


@pytest.fixture
def served(tmp_path):
    agent = _agent(tmp_path)
    agent.start_dashboard()
    yield agent, f"http://127.0.0.1:{agent._http.server_address[1]}"
    agent.stop_dashboard()


# ---- characterization: through BondAgent.start_dashboard -------------------


def test_status_read_is_open_and_is_the_status_document(served, monkeypatch):
    agent, base = served
    monkeypatch.setattr(agent, "status_dict", lambda: {"marker": "status-document"})
    status, body = _call(base, "GET", "/api/status")
    assert status == 200
    assert body == {"marker": "status-document"}


def test_announce_without_a_token_is_refused(served):
    _agent_, base = served
    status, body = _call(base, "POST", "/api/legs/announce", {"name": "p", "port": 51999})
    assert status == 401
    assert body == {"error": "bad or missing bearer token"}


def test_announce_with_the_token_adds_a_dynamic_leg(served):
    agent, base = served
    status, body = _call(
        base,
        "POST",
        "/api/legs/announce",
        {"name": "phone", "host": PHONE_HOST, "port": 51999},
        token=agent.console_token(),
    )
    assert status == 200
    assert body["leg"] == "phone"
    assert body["endpoint"] == f"{PHONE_HOST}:51999"
    assert agent.dynamic.remaining("phone") is not None


def test_announce_with_a_non_object_body_is_refused(served):
    agent, base = served
    status, _ = _call(base, "POST", "/api/legs/announce", [1, 2], token=agent.console_token())
    assert status == 400


def test_leg_write_without_a_token_is_refused(served):
    _agent_, base = served
    status, _ = _call(base, "PUT", "/api/legs/att", {"tier": 2})
    assert status == 401


def test_leg_write_with_the_token_applies(served):
    agent, base = served
    status, body = _call(base, "PUT", "/api/legs/att", {"tier": 2}, token=agent.console_token())
    assert status == 200
    assert body["leg"] == "att"
    assert agent.paths[0].config.tier == 2


def test_leg_write_refuses_a_non_finite_value(served):
    """#396: `1e999` is inf to json, and inf must be a 400, not a stored value."""
    agent, base = served
    status, body = _call(
        base, "PUT", "/api/legs/att", b'{"weight": 1e999}', token=agent.console_token()
    )
    assert status == 400
    assert "finite" in body["error"]


def test_leg_write_to_an_unknown_leg_is_a_404(served):
    agent, base = served
    status, body = _call(base, "PUT", "/api/legs/nope", {"tier": 2}, token=agent.console_token())
    assert status == 404
    assert body == {"error": "no such leg: nope"}


def test_unknown_post_route_is_a_404(served):
    _agent_, base = served
    status, _ = _call(base, "POST", "/api/nothing", {})
    assert status == 404


# ---- the seam: the same handler against a fake, with no BondAgent ----------


class FakeSeam:
    """The whole of what the console may ask of the agent."""

    def __init__(self) -> None:
        self.dynamic = DynamicLegs()
        self.pairing = PairingRequests()
        self.writes: list[tuple[str, dict]] = []
        self.series_since: list[int | None] = []

    def console_token(self) -> str:
        return "fake-token"

    def status_dict(self) -> dict[str, Any]:
        return {"fake": True}

    def set_leg_fields(self, name: str, fields: dict[str, Any]) -> dict[str, Any]:
        if name != "known":
            raise KeyError(name)
        for value in fields.values():
            if isinstance(value, float) and not math.isfinite(value):
                raise ValueError("weight must be a finite number")
        self.writes.append((name, fields))
        return dict(fields)

    def series_payload(self, since: int | None) -> dict[str, Any]:
        self.series_since.append(since)
        return {"points": [], "count": 0}

    def discovery_roster(self) -> list[dict[str, Any]]:
        return []

    def issue_device_key(self, name: str) -> dict[str, Any] | None:
        return None


@pytest.fixture
def fake():
    seam = FakeSeam()
    server = ThreadingHTTPServer(("127.0.0.1", 0), console.make_handler(seam))
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield seam, f"http://127.0.0.1:{server.server_address[1]}"
    server.shutdown()
    server.server_close()


def test_bond_agent_satisfies_the_seam(tmp_path):
    agent = _agent(tmp_path)
    for member in (
        "dynamic",
        "pairing",
        "console_token",
        "status_dict",
        "set_leg_fields",
        "discovery_roster",
        "issue_device_key",
        "series_payload",
    ):
        assert hasattr(agent, member), member
    assert agent.series_payload(None)["count"] == 0


def test_fake_status_read_needs_no_token(fake):
    _seam, base = fake
    assert _call(base, "GET", "/api/status") == (200, {"fake": True})


def test_fake_series_passes_since_through(fake):
    seam, base = fake
    assert _call(base, "GET", "/api/series?since=123")[0] == 200
    assert _call(base, "GET", "/api/series?since=junk")[0] == 200
    assert seam.series_since == [123, None]


def test_fake_discovery_roster_refuses_a_missing_or_wrong_token(fake):
    # The roster carries peer-proof keys, so reading it needs the same
    # authority as a write: a paired device certificate or the bearer token.
    _, base = fake
    assert _call(base, "GET", "/api/discovery/roster")[0] == 401
    assert _call(base, "GET", "/api/discovery/roster", token="wrong")[0] == 401


def test_fake_discovery_roster_read_with_the_token(fake):
    seam, base = fake
    status, body = _call(base, "GET", "/api/discovery/roster", token=seam.console_token())
    assert status == 200
    assert isinstance(body, list)


def test_fake_wrong_token_is_refused_on_every_write_route(fake):
    seam, base = fake
    for method, path in (
        ("POST", "/api/legs/announce"),
        ("POST", "/api/legs/withdraw"),
        ("POST", "/api/legs/pair/approve"),
        ("PUT", "/api/legs/known"),
    ):
        status, _ = _call(base, method, path, {"name": "x"}, token="wrong")
        assert status == 401, (method, path)
    assert seam.writes == []


def test_fake_announce_reaches_the_seam(fake):
    seam, base = fake
    status, body = _call(
        base,
        "POST",
        "/api/legs/announce",
        {"name": "phone", "host": PHONE_HOST, "port": 51999},
        token="fake-token",
    )
    assert status == 200
    assert body["endpoint"] == f"{PHONE_HOST}:51999"
    assert seam.dynamic.remaining("phone") is not None
    status, body = _call(base, "POST", "/api/legs/withdraw", {"name": "phone"}, token="fake-token")
    assert (status, body) == (200, {"leg": "phone", "withdrawn": True})


def test_fake_announce_with_an_infinite_tier_is_a_400(fake):
    _seam, base = fake
    status, _ = _call(
        base,
        "POST",
        "/api/legs/announce",
        b'{"name": "p", "host": "' + PHONE_HOST.encode() + b'", "port": 51999, "tier": 1e999}',
        token="fake-token",
    )
    assert status == 400


def test_fake_leg_write_reaches_the_seam(fake):
    seam, base = fake
    status, body = _call(base, "PUT", "/api/legs/known", {"tier": 2}, token="fake-token")
    assert (status, body) == (200, {"leg": "known", "applied": {"tier": 2}})
    assert seam.writes == [("known", {"tier": 2})]


def test_fake_leg_write_refusals(fake):
    _seam, base = fake
    assert _call(base, "PUT", "/api/legs/nope", {"tier": 2}, token="fake-token")[0] == 404
    status, body = _call(base, "PUT", "/api/legs/known", b'{"weight": 1e999}', token="fake-token")
    assert status == 400 and "finite" in body["error"]
    assert _call(base, "PUT", "/api/legs/known", b"[1]", token="fake-token")[0] == 400


# A made-up router-LAN address. It has to be private, because only a private
# source is one the router can dial and so only then does it beat the claim.
LAN_SOURCE = "192.168.99.20"  # leak-guard-allow


def test_announce_host_prefers_the_lan_source_and_warns_once(caplog):
    """#252: the packet beats the claim, and the warning is once per leg."""
    warned: dict[str, str] = {}
    body = {"host": "192.0.2.22"}
    with caplog.at_level(logging.WARNING, logger="zippie.agent"):
        first = console._announce_host_for(body, LAN_SOURCE, warned, "iphone")
        second = console._announce_host_for(body, LAN_SOURCE, warned, "iphone")
    assert first == second == LAN_SOURCE
    assert len([r for r in caplog.records if "announced host" in r.getMessage()]) == 1


def test_token_check_is_bearer_only():
    assert console._token_matches("Bearer t0k", "t0k")
    assert not console._token_matches("t0k", "t0k")
    assert not console._token_matches(None, "t0k")
    assert not console._token_matches("Bearer wrong", "t0k")


def _raw_get(base: str, path: str, headers: dict[str, str] | None = None):
    import http.client
    from urllib.parse import urlsplit

    parts = urlsplit(base)
    conn = http.client.HTTPConnection(parts.hostname, parts.port, timeout=5)
    try:
        conn.request("GET", path, headers=headers or {})
        resp = conn.getresponse()
        return resp.status, {k.lower(): v for k, v in resp.getheaders()}, resp.read()
    finally:
        conn.close()


def test_dashboard_html_etag_304_and_gzip(fake, tmp_path, monkeypatch):
    import gzip

    _seam, base = fake
    html_file = tmp_path / "index.html"
    content = "<!doctype html><html><body>" + ("zippie dashboard " * 120) + "</body></html>"
    html_file.write_text(content, encoding="utf-8")
    monkeypatch.setattr(console, "_DASHBOARD_CANDIDATES", (html_file,))
    monkeypatch.setattr(console, "_DASHBOARD_CACHE", None)

    status, headers, body = _raw_get(base, "/", headers={"Accept-Encoding": "gzip"})
    assert status == 200
    assert headers.get("content-encoding") == "gzip"
    assert headers.get("vary") == "Accept-Encoding"
    etag = headers.get("etag")
    assert etag
    assert gzip.decompress(body).decode("utf-8") == content

    status_304, headers_304, body_304 = _raw_get(
        base, "/index.html", headers={"If-None-Match": etag, "Accept-Encoding": "gzip"}
    )
    assert status_304 == 304
    assert body_304 == b""
    assert headers_304.get("etag") == etag

    updated = content + "<p>updated</p>"
    html_file.write_text(updated, encoding="utf-8")
    status_new, headers_new, body_new = _raw_get(base, "/", headers={"If-None-Match": etag})
    assert status_new == 200
    assert headers_new.get("etag") != etag
    assert "content-encoding" not in headers_new
    assert body_new.decode("utf-8") == updated


def test_status_and_roster_compress_when_gzip_accepted(fake, monkeypatch):
    import gzip

    seam, base = fake
    big_status = {"legs": [{"name": f"leg-{i}", "detail": "x" * 64} for i in range(30)]}
    big_roster = [{"name": f"phone-{i}", "label": "y" * 64} for i in range(30)]
    monkeypatch.setattr(seam, "status_dict", lambda: big_status)
    monkeypatch.setattr(seam, "discovery_roster", lambda: big_roster)

    auth = {"Authorization": f"Bearer {seam.console_token()}"}
    for path, expected in (("/api/status", big_status), ("/api/discovery/roster", big_roster)):
        status, headers, body = _raw_get(base, path, headers={"Accept-Encoding": "gzip", **auth})
        assert status == 200
        assert headers.get("content-encoding") == "gzip"
        assert headers.get("vary") == "Accept-Encoding"
        assert json.loads(gzip.decompress(body)) == expected

        plain_status, plain_headers, plain_body = _raw_get(base, path, headers=auth)
        assert plain_status == 200
        assert "content-encoding" not in plain_headers
        assert json.loads(plain_body) == expected


def test_a_withdraw_says_why_when_the_phone_knows(fake):
    seam, base = fake
    status, _ = _call(
        base,
        "POST",
        "/api/legs/announce",
        {"name": "phone", "host": PHONE_HOST, "port": 51999},
        token="fake-token",
    )
    assert status == 200
    status, body = _call(
        base,
        "POST",
        "/api/legs/withdraw",
        {"name": "phone", "reason": "off_by_choice"},
        token="fake-token",
    )
    assert (status, body) == (200, {"leg": "phone", "withdrawn": True, "reason": "off_by_choice"})
    assert seam.dynamic.remaining("phone") is None


def test_an_unknown_withdraw_reason_is_dropped_and_the_leg_still_leaves(fake):
    seam, base = fake
    status, _ = _call(
        base,
        "POST",
        "/api/legs/announce",
        {"name": "phone", "host": PHONE_HOST, "port": 51999},
        token="fake-token",
    )
    assert status == 200
    status, body = _call(
        base,
        "POST",
        "/api/legs/withdraw",
        {"name": "phone", "reason": "failed_radio"},
        token="fake-token",
    )
    assert (status, body) == (200, {"leg": "phone", "withdrawn": True})
    assert seam.dynamic.remaining("phone") is None


def test_a_reason_alone_creates_no_leg(fake):
    """A phone that never announced may say why it is quiet (#651). The router
    answers with the reason and keeps it, and no leg, lease or route appears."""
    seam, base = fake
    status, body = _call(
        base,
        "POST",
        "/api/legs/withdraw",
        {"name": "phone", "reason": "budget_exhausted"},
        token=seam.console_token(),
    )
    assert (status, body) == (
        200,
        {"leg": "phone", "withdrawn": False, "reason": "budget_exhausted"},
    )
    assert seam.dynamic.live() == []
    assert seam.dynamic.remaining("phone") is None
    assert seam.dynamic.withdrawn() == [("phone", "budget_exhausted")]


def test_the_status_document_carries_the_reason_on_the_leg_and_in_withdrawn_legs(served):
    agent, base = served
    announce = {"name": "phone", "host": PHONE_HOST, "port": 51999}
    status, _ = _call(base, "POST", "/api/legs/announce", announce, token=agent.console_token())
    assert status == 200
    agent.reconcile_dynamic_legs()
    status, body = _call(
        base,
        "POST",
        "/api/legs/withdraw",
        {"name": "phone", "reason": "cellular_unbound"},
        token=agent.console_token(),
    )
    assert (status, body) == (
        200,
        {"leg": "phone", "withdrawn": True, "reason": "cellular_unbound"},
    )
    # The leg row is in the document until the next control pass, and it carries the reason.
    status, doc = _call(base, "GET", "/api/status")
    assert status == 200
    row = next(p for p in doc["paths"] if p["name"] == "phone")
    assert row["withdraw_reason"] == "cellular_unbound"
    assert doc["withdrawn_legs"] == [{"name": "phone", "reason": "cellular_unbound"}]
    # Once the leg is gone the reason stays in withdrawn_legs for its lease.
    agent.reconcile_dynamic_legs()
    status, doc = _call(base, "GET", "/api/status")
    assert status == 200
    assert "phone" not in [p["name"] for p in doc["paths"]]
    assert doc["withdrawn_legs"] == [{"name": "phone", "reason": "cellular_unbound"}]
    # The next announcement clears it.
    status, _ = _call(base, "POST", "/api/legs/announce", announce, token=agent.console_token())
    assert status == 200
    status, doc = _call(base, "GET", "/api/status")
    assert doc["withdrawn_legs"] == []


def test_encode_body_uses_level_one_gzip_and_zero_mtime():
    import gzip

    assert console.GZIP_COMPRESS_LEVEL == 1
    raw = json.dumps({"legs": [{"name": f"leg-{i}", "x": "a" * 64} for i in range(25)]}).encode(
        "utf-8"
    )
    body, enc = console.encode_body(raw, "gzip")
    assert enc == "gzip"
    assert body[:2] == b"\x1f\x8b"
    assert body[4:8] == b"\x00\x00\x00\x00"
    assert gzip.decompress(body) == raw
    assert body == gzip.compress(raw, compresslevel=1, mtime=0)


def test_cached_status_http_serves_gzip_and_plain_with_zero_subprocesses(served, monkeypatch):
    import gzip
    import subprocess

    agent, base = served
    doc = {
        "marker": "tick-cached",
        "legs": [{"name": f"leg-{i}", "detail": "z" * 64} for i in range(25)],
    }
    agent._publish_status(doc)

    subproc_calls = 0

    def _forbid_subproc(*args, **kwargs):
        nonlocal subproc_calls
        subproc_calls += 1
        raise AssertionError("subprocess.run must not be called on cached /api/status hits")

    status_calls = 0

    def _forbid_status_dict():
        nonlocal status_calls
        status_calls += 1
        raise AssertionError("status_dict must not be called on cached /api/status hits")

    monkeypatch.setattr(subprocess, "run", _forbid_subproc)
    monkeypatch.setattr(agent, "status_dict", _forbid_status_dict)

    for _ in range(3):
        gz_status, gz_headers, gz_body = _raw_get(
            base, "/api/status", headers={"Accept-Encoding": "gzip"}
        )
        assert gz_status == 200
        assert gz_headers.get("content-encoding") == "gzip"
        assert gz_headers.get("vary") == "Accept-Encoding"
        assert json.loads(gzip.decompress(gz_body)) == doc

        plain_status, plain_headers, plain_body = _raw_get(base, "/api/status")
        assert plain_status == 200
        assert "content-encoding" not in plain_headers
        assert plain_headers.get("vary") == "Accept-Encoding"
        assert json.loads(plain_body) == doc

    assert subproc_calls == 0
    assert status_calls == 0


def test_console_writes_invalidate_cached_status(served, monkeypatch):
    """PUT /api/legs/* and POST /api/legs/* writes immediately invalidate cached status."""
    agent, base = served
    agent.pairing = PairingRequests(host_ok=lambda _h: True)
    token = agent.console_token()
    live_seq = [0]

    def _live_status():
        live_seq[0] += 1
        return {"source": "live", "seq": live_seq[0]}

    monkeypatch.setattr(agent, "status_dict", _live_status)

    def _seed_and_check_invalidated(action):
        agent._publish_status({"source": "stale"})
        assert _call(base, "GET", "/api/status") == (200, {"source": "stale"})
        action()
        status, body = _call(base, "GET", "/api/status")
        assert status == 200
        assert body["source"] == "live"

    _seed_and_check_invalidated(
        lambda: assert_status_200(_call(base, "PUT", "/api/legs/att", {"tier": 2}, token=token))
    )
    _seed_and_check_invalidated(
        lambda: assert_status_200(
            _call(
                base,
                "POST",
                "/api/legs/announce",
                {"name": "phone", "host": PHONE_HOST, "port": 51999},
                token=token,
            )
        )
    )
    _seed_and_check_invalidated(
        lambda: assert_status_200(
            _call(base, "POST", "/api/legs/withdraw", {"name": "phone"}, token=token)
        )
    )

    pair_code = [""]

    def _do_pair_ask():
        code, body = _call(
            base,
            "POST",
            "/api/legs/pair",
            {"name": "phone", "label": "Phone", "link": "ethernet"},
        )
        assert code == 200
        pair_code[0] = body["code"]

    _seed_and_check_invalidated(_do_pair_ask)
    _seed_and_check_invalidated(
        lambda: assert_status_200(
            _call(
                base,
                "POST",
                "/api/legs/pair/approve",
                {"code": pair_code[0]},
                token=token,
            )
        )
    )
    _seed_and_check_invalidated(
        lambda: assert_status_200(
            _call(
                base,
                "POST",
                "/api/legs/pair",
                {"name": "phone", "label": "Phone", "link": "ethernet", "code": pair_code[0]},
            )
        )
    )


def assert_status_200(result: tuple[int, Any]) -> None:
    assert result[0] == 200, result


def test_relay_stats_follow_only_the_current_lease(served):
    agent, base = served

    def renew(**extra):
        status, _ = _call(
            base,
            "POST",
            "/api/legs/announce",
            {"name": "phone", "host": PHONE_HOST, "port": 51999, **extra},
            token=agent.console_token(),
        )
        assert status == 200
        agent.reconcile_dynamic_legs()
        path = next(p for p in agent.paths if p.name == "phone")
        return agent._path_status(path).get("relay_stats")

    silent = dict(listener="ready", from_router=0, refused=0, errors=0)
    receiving = dict(
        silent,
        from_router=3,
        first_ms=1000,
        last_ms=2000,
        refused=1,
        refused_source="ipv6-mapped",
        errors=1,
        last_error="up",
    )
    assert renew(relay_stats=silent) == silent
    assert renew(relay_stats={**receiving, "extra": "private"}) == receiving
    assert renew() is None
    for bad in (
        [],
        dict(silent, errors=True),
        dict(silent, from_router=-1),
        dict(silent, listener="private"),
        dict(silent, last_error="private"),
        dict(silent, refused_source="private"),
        dict(silent, first_ms=42),
    ):
        assert renew(relay_stats=bad) is None
    assert renew(relay_stats=receiving) == receiving
    path = next(p for p in agent.paths if p.name == "phone")
    assert agent.dynamic.withdraw("phone")
    assert "relay_stats" not in agent._path_status(path)
