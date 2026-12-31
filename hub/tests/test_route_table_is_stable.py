"""Characterization tests: every route answers as it did before the split.

`make_handler` measured cyclomatic 23 against a cap of 15 - the hub's entire
HTTP surface in one function: routing, the primary-router paths, health, and
static serving with its path-traversal defences (#58).

Splitting that is a pure refactor, and a refactor needs its behaviour PINNED
BEFORE it moves rather than checked after. These tests were written and made
green against the unsplit function, then re-run against the split one. They
assert what a caller observes - status codes, content types, bodies - and
nothing about the internal shape, so they stay honest whichever way the seams
end up drawn.

The static block is the part worth being careful with. It carries two defences
that exist because of real findings, and both are asserted here rather than
trusted to survive a move:

  - confinement via `is_relative_to` rather than `startswith`, because
    "/app-evil".startswith("/app") is true and a sibling directory escapes it
  - `is_file()` INSIDE the try, because a filename past NAME_MAX raises
    ENAMETOOLONG and, with the call outside, that escaped the handler and the
    caller got a connection reset instead of a 404 - one long GET against the
    process whose whole job is to keep answering
"""

from __future__ import annotations

import http.client
import json
import threading
from http.server import ThreadingHTTPServer

import pytest

import hub


@pytest.fixture
def hub_at(tmp_path, monkeypatch):
    """The real hub, with a static root under our control."""
    static = tmp_path / "static"
    static.mkdir()
    (static / "index.html").write_text("<h1>hub</h1>", encoding="utf-8")
    (static / "hub.js").write_text("// js", encoding="utf-8")
    (static / "hub.css").write_text("/* css */", encoding="utf-8")
    monkeypatch.setattr(hub, "STATIC", static)

    started = {}

    def start(routers=None, *, reg=None):
        routers = routers if routers is not None else []
        if reg is None:
            reg = hub.Registry(routers)
        srv = ThreadingHTTPServer(("127.0.0.1", 0), hub.make_handler(reg, routers))
        srv.daemon_threads = True
        threading.Thread(
            target=srv.serve_forever,
            kwargs={"poll_interval": 0.01},
            daemon=True,
        ).start()
        started["srv"] = srv
        return f"127.0.0.1:{srv.server_address[1]}"

    try:
        yield start
    finally:
        srv = started.get("srv")
        if srv is not None:
            srv.shutdown()
            srv.server_close()


def _req(hostport, method, path, body=None, headers=None):
    conn = http.client.HTTPConnection(hostport, timeout=10)
    try:
        conn.request(method, path, body=body, headers=headers or {})
        r = conn.getresponse()
        return r.status, dict(r.getheaders()), r.read()
    finally:
        conn.close()


# ------------------------------------------------------------------ health
@pytest.mark.parametrize("path", ["/livez", "/readyz"])
def test_health_endpoints_answer_ok_as_plain_text(hub_at, path):
    """Separate from liveness on purpose upstream; both must stay trivial and
    must never depend on a router being configured."""
    at = hub_at()
    code, headers, body = _req(at, "GET", path)
    assert code == 200
    assert body == b"ok"
    assert headers["Content-Type"].startswith("text/plain")


# ------------------------------------------------------------- the hub's own
def test_api_nodes_answers_from_the_registry_with_no_routers(hub_at):
    at = hub_at()
    code, headers, body = _req(at, "GET", "/api/nodes")
    assert code == 200
    assert headers["Content-Type"] == "application/json"
    assert json.loads(body) == {"nodes": []}


# ------------------------------------------------- the primary-router paths
@pytest.mark.parametrize("path", ["/api/status", "/api/series"])
def test_primary_router_paths_503_when_none_is_configured(hub_at, path):
    """503 rather than 404: the route exists, the dependency does not."""
    at = hub_at()
    code, _, body = _req(at, "GET", path)
    assert code == 503
    assert json.loads(body)["error"] == "no router configured"


# ---------------------------------------------------------------- static
def test_root_serves_index_html(hub_at):
    at = hub_at()
    code, headers, body = _req(at, "GET", "/")
    assert code == 200
    assert b"<h1>hub</h1>" in body
    assert headers["Content-Type"] == "text/html; charset=utf-8"


@pytest.mark.parametrize(
    "name,ctype",
    [
        ("/hub.js", "text/javascript"),
        ("/hub.css", "text/css"),
        ("/index.html", "text/html; charset=utf-8"),
    ],
)
def test_static_files_get_their_content_type(hub_at, name, ctype):
    at = hub_at()
    code, headers, _ = _req(at, "GET", name)
    assert code == 200
    assert headers["Content-Type"] == ctype


def test_an_unknown_file_is_404_not_an_error(hub_at):
    at = hub_at()
    code, _, body = _req(at, "GET", "/nope.js")
    assert code == 404
    assert body == b"not found"


# ------------------------------------------------- the defences, explicitly
@pytest.mark.parametrize(
    "attack",
    [
        "/../etc/passwd",
        "/%2e%2e%2f%2e%2e%2fetc%2fpasswd",
        "/..%2f..%2fetc%2fpasswd",
        "/subdir/../../etc/passwd",
    ],
)
def test_traversal_is_refused(hub_at, attack):
    """unquote BEFORE the check, or the encoded form walks straight past one
    that only sees the string it was asked for."""
    at = hub_at()
    code, _, _ = _req(at, "GET", attack)
    assert code == 404, f"{attack} was not refused"


def test_a_sibling_directory_cannot_escape_the_root(hub_at, tmp_path):
    """The reason confinement uses is_relative_to and not startswith:
    "/app-evil".startswith("/app") is true."""
    sibling = tmp_path / "static-evil"
    sibling.mkdir()
    (sibling / "secret.txt").write_text("stolen", encoding="utf-8")
    at = hub_at()
    code, _, body = _req(at, "GET", "/../static-evil/secret.txt")
    assert code == 404
    assert b"stolen" not in body


def test_an_overlong_filename_is_a_404_and_not_a_dropped_connection(hub_at):
    """ENAMETOOLONG from is_file() used to escape the handler, so any client
    could reset the connection with one long GET."""
    at = hub_at()
    code, _, _ = _req(at, "GET", "/" + "a" * 400 + ".js")
    assert code == 404


# ------------------------------------------------------------------- POST
def test_post_to_an_unknown_path_is_404(hub_at):
    at = hub_at()
    code, _, body = _req(at, "POST", "/api/nodes", body=b"{}")
    assert code == 404
    assert body == b"not found"


def test_post_report_without_auth_is_refused(hub_at):
    """The auth rejection path is named in this issue's acceptance criteria, so
    it is asserted rather than assumed to survive the move."""
    at = hub_at()
    code, _, _ = _req(
        at,
        "POST",
        "/api/report",
        body=b"{}",
        headers={"Content-Type": "application/json"},
    )
    assert code in (401, 403), f"unauthenticated report got {code}"


@pytest.mark.parametrize("payload", [[], "phone", 1, True, None])
def test_post_report_rejects_json_scalars_and_arrays(hub_at, monkeypatch, payload):
    monkeypatch.setenv("ZIPPIE_HUB_TOKEN", "test-report-token")
    at = hub_at()
    code, headers, body = _req(
        at,
        "POST",
        "/api/report",
        body=json.dumps(payload),
        headers={
            "Authorization": "Bearer test-report-token",
            "Content-Type": "application/json",
        },
    )
    assert code == 400
    assert headers["Content-Type"] == "application/json"
    assert json.loads(body) == {"error": "body must be JSON with a name"}
    assert json.loads(_req(at, "GET", "/api/nodes")[2]) == {"nodes": []}


def _report(at, name, **fields):
    return _req(
        at,
        "POST",
        "/api/report",
        body=json.dumps({"name": name, **fields}),
        headers={
            "Authorization": "Bearer test-report-token",
            "Content-Type": "application/json",
        },
    )


def test_post_report_rejects_an_over_long_name(hub_at, monkeypatch):
    monkeypatch.setenv("ZIPPIE_HUB_TOKEN", "test-report-token")
    at = hub_at()
    assert _report(at, "x" * 65)[0] == 400
    assert _report(at, "")[0] == 400
    assert _report(at, "x" * 64)[0] == 200


def test_post_report_refuses_a_new_client_past_the_cap(hub_at, monkeypatch):
    import hub as hub_mod

    monkeypatch.setenv("ZIPPIE_HUB_TOKEN", "test-report-token")
    monkeypatch.setattr(hub_mod, "CLIENT_MAX", 2)
    at = hub_at()
    assert _report(at, "a")[0] == 200
    assert _report(at, "b")[0] == 200
    code, _, body = _report(at, "c")
    assert code == 400
    assert json.loads(body) == {"error": "too many clients"}
    assert _report(at, "a")[0] == 200


def test_report_refuses_leg_churn_over_http(hub_at, monkeypatch):
    monkeypatch.setenv("ZIPPIE_HUB_TOKEN", "test-report-token")
    monkeypatch.setattr(hub, "CLIENT_LEG_MAX", 1)
    at = hub_at()
    assert _report(at, "client", paths=[{"interface": "wan"}])[0] == 200
    code, _, body = _report(at, "client", paths=[{"interface": "extra"}])
    assert code == 400 and json.loads(body)["error"]
    (client,) = json.loads(_req(at, "GET", "/api/nodes")[2])["nodes"]
    (leg,) = client["legs"]
    assert leg["interface"] == "wan" and not leg.get("missing")


def test_deployed_roster_keeps_both_silent_relays_in_nodes(
    hub_at, deployed_routers, monkeypatch
):
    (router,) = deployed_routers
    reg = hub.Registry(deployed_routers)
    at = hub_at(deployed_routers, reg=reg)
    first, second = router["relay_slots"][1:]
    paths = [
        {
            "name": name,
            "relay_endpoint": "relay",
            "effective_weight": 1,
            "in_bond": True,
        }
        for name in router["relay_slots"]
    ]
    # DESIGN-hub.md, omission example. Epoch + 100 s is 1 min 40 s UTC.
    first_seen = "1970-01-01T00:01:40+00:00"
    monkeypatch.setattr(hub.time, "time", lambda: 100)
    reg.note_router(router["name"], {"paths": paths})
    (live,) = json.loads(_req(at, "GET", "/api/nodes")[2])["nodes"]
    assert live["carrying"] == 3 and live["lastSeen"] == first_seen
    monkeypatch.setattr(hub.time, "time", lambda: 165)
    reg.note_router(router["name"], {"paths": paths[:1]})
    code, _, body = _req(at, "GET", "/api/nodes")
    assert code == 200
    (partial,) = json.loads(body)["nodes"]
    assert partial["carrying"] == 1 and len(partial["legs"]) == 6
    assert partial["lastSeen"] == "1970-01-01T00:02:45+00:00"
    missing = {p["name"]: p for p in partial["legs"] if p.get("missing")}
    for name in first, second:
        leg = missing[name]
        assert leg["state"] == "down" and leg["effective_weight"] == 0
        assert leg["lastSeen"] == first_seen
        assert leg["last_error"] == "absent from report"
