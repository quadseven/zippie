"""The hub keeps answering while a router is slow, and one node's bad number
stays that node's own."""

from __future__ import annotations

import http.client
import json
import threading
import time

import pytest

import hub


def _get(port: int, path: str) -> tuple[int, bytes]:
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    try:
        conn.request("GET", path)
        resp = conn.getresponse()
        return resp.status, resp.read()
    finally:
        conn.close()


def _post(port: int, path: str, body: bytes) -> int:
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    try:
        conn.request(
            "POST",
            path,
            body=body,
            headers={
                "Authorization": "Bearer made-up",
                "Content-Type": "application/json",
            },
        )
        resp = conn.getresponse()
        resp.read()
        return resp.status
    finally:
        conn.close()


@pytest.fixture
def running(monkeypatch):
    monkeypatch.setenv("ZIPPIE_HUB_TOKEN", "made-up")
    routers = [{"name": "r1", "status_url": "http://127.0.0.1:1/api/status"}]
    reg = hub.Registry(routers)
    srv = hub._HubHTTPServer(("127.0.0.1", 0), hub.make_handler(reg, routers))
    threading.Thread(
        target=srv.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True
    ).start()
    yield reg, srv.server_address[1]
    srv.shutdown()
    srv.server_close()


def test_a_slow_router_does_not_take_every_connection(running, monkeypatch):
    # Each reader of the history waits for the same slow fetch. As many of them
    # as the hub holds connections left none for /livez, and the pod was killed.
    reg, port = running
    release, fetches = threading.Event(), []

    def slow(url):
        fetches.append(url)
        release.wait(5)
        return {"points": [], "capacity": 1, "downsampled": False}

    monkeypatch.setattr(hub, "_fetch_router_series", slow)
    answers = []
    readers = [
        threading.Thread(target=lambda: answers.append(_get(port, "/api/series")[0]))
        for _ in range(32)
    ]
    for reader in readers:
        reader.start()
    # 32 connections, 8 of them for the history.
    refused = 24
    deadline = time.monotonic() + 4
    while len(answers) < refused and time.monotonic() < deadline:
        time.sleep(0.01)
    try:
        assert answers == [503] * refused
        assert _get(port, "/livez")[0] == 200
        assert _get(port, "/api/nodes")[0] == 200
    finally:
        release.set()
        for reader in readers:
            reader.join(5)
    assert sorted(answers) == [200] * 8 + [503] * refused
    assert len(fetches) == 1
    # Nobody waits any more, so the next reader is served.
    assert _get(port, "/api/series")[0] == 200


@pytest.mark.parametrize("number", ["NaN", "Infinity", "-Infinity", "1e999"])
def test_a_number_that_json_does_not_know_reaches_no_reader(running, number):
    _reg, port = running
    leg = '{"name":"cell","interface":"rmnet0","effective_weight":%s,"rtt_ms":%s}'
    for name, value in (("bad", number), ("good", "1.5")):
        body = '{"name":"%s","paths":[%s]}' % (name, leg % (value, value))
        assert _post(port, "/api/report", body.encode()) == 200

    def refuse(word):
        raise AssertionError(f"{word} is not JSON, a browser refuses the page")

    status, page = _get(port, "/api/nodes")
    nodes = {n["name"]: n for n in json.loads(page, parse_constant=refuse)["nodes"]}
    assert status == 200
    # The phone stays on the page; only the number is gone, and only its own.
    for name, value in (("bad", None), ("good", 1.5)):
        (cell,) = nodes[name]["legs"]
        assert (cell["effective_weight"], cell["rtt_ms"]) == (value, value)


def test_a_router_status_is_read_the_same_way():
    assert hub.read_json(b'{"a": NaN, "b": 1.5, "c": -Infinity, "d": 1e999}') == {
        "a": None,
        "b": 1.5,
        "c": None,
        "d": None,
    }
