"""One bad answer, one bad client and one slow reader each stay their own."""

from __future__ import annotations

import gzip
import http.client
import http.server
import threading
import time

import pytest
from test_hub_stays_up import _get, _post, running  # noqa: F401

import hub


@pytest.fixture
def router():
    """A router that answers whatever the test gives it."""
    answer = {"head": b"", "body": b"", "wait": None}

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            if answer["wait"] is not None:
                answer["wait"].wait(5)
            self.wfile.write(
                b"HTTP/1.1 200 OK\r\n" + answer["head"] + b"\r\n" + answer["body"]
            )
            self.close_connection = True

        def log_message(self, *_args):
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(
        target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True
    ).start()
    yield answer, f"http://127.0.0.1:{server.server_address[1]}"
    server.shutdown()
    server.server_close()


@pytest.mark.parametrize(
    ("head", "body"),
    [
        (b"Content-Length: 500\r\n", b'{"paths": ['),
        (b"Content-Length: 500\r\n", b'{"paths": []}'),
        (b"Transfer-Encoding: chunked\r\n", b"ff\r\n{"),
        (b"Content-Encoding: gzip\r\n", gzip.compress(b"{}")[:-6]),
    ],
)
def test_an_answer_cut_short_is_a_router_that_does_not_answer(router, head, body):
    answer, url = router
    answer.update(head=head, body=body)
    status, _there = hub.fetch_router_status("r1", url + "/api/status")
    assert status is None


def test_the_poller_outlives_a_router_it_cannot_read(monkeypatch):
    routers = [{"name": "bad", "status_url": "http://127.0.0.1:1/api/status"}]
    reg, stop, asked = hub.Registry(routers), threading.Event(), []

    def unreadable(name, url):
        asked.append(name)
        if len(asked) > 1:
            stop.set()
        raise RuntimeError("a shape nobody thought of")

    monkeypatch.setattr(hub, "fetch_router_status", unreadable)
    monkeypatch.setattr(hub, "POLL_INTERVAL_S", 0.01)
    poller = threading.Thread(
        target=hub.poll_routers, args=(reg, routers, stop), daemon=True
    )
    poller.start()
    poller.join(5)
    assert asked == ["bad", "bad"]


@pytest.mark.parametrize("packed", [True, False])
def test_an_answer_larger_than_any_real_one_is_not_kept(router, monkeypatch, packed):
    monkeypatch.setattr(hub, "ROUTER_BODY_MAX", 1000, raising=False)
    answer, url = router
    body = b'{"points": [], "x": "' + b"a" * 100_000 + b'"}'
    if packed:
        body = gzip.compress(body)
        assert len(body) < 1000
        answer["head"] = b"Content-Encoding: gzip\r\n"
    answer["body"] = body
    assert hub.fetch_router_status("r1", url + "/api/status")[0] is None
    with pytest.raises(ValueError):
        hub._fetch_router_series(url + "/api/series")


def test_live_reads_leave_connections_for_everyone_else(monkeypatch, router):
    monkeypatch.setenv("ZIPPIE_HUB_TOKEN", "made-up")
    answer, url = router
    answer.update(body=b"{}", wait=threading.Event())
    routers = [{"name": "r1", "status_url": url + "/api/status"}]
    server = hub._HubHTTPServer(
        ("127.0.0.1", 0), hub.make_handler(hub.Registry(routers), routers)
    )
    threading.Thread(
        target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True
    ).start()
    port, answers = server.server_address[1], []

    def live():
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=8)
        conn.request(
            "GET", "/api/series?live=1", headers={"Authorization": "Bearer made-up"}
        )
        answers.append(conn.getresponse().status)
        conn.close()

    readers = [threading.Thread(target=live) for _ in range(32)]
    for reader in readers:
        reader.start()
    deadline = time.monotonic() + 3
    while len(answers) < 24 and time.monotonic() < deadline:
        time.sleep(0.01)
    try:
        assert answers == [503] * 24
        assert _get(port, "/livez")[0] == 200
    finally:
        answer["wait"].set()
        for reader in readers:
            reader.join(5)
        server.shutdown()
        server.server_close()
    assert sorted(answers) == [200] * 8 + [503] * 24


def test_a_configured_router_always_has_room_for_its_witness():
    reg = hub.Registry([{"name": "r1", "status_url": "http://192.0.2.1/api/status"}])
    for n in range(hub.CLIENT_MAX):
        assert reg.note_home_witness(f"other-{n}", received=1)
    assert not reg.note_home_witness("one-more", received=1)
    assert reg.note_home_witness("r1", received=1)
    assert reg.home_receiving("r1")


def test_one_leg_named_many_times_is_many_legs(running):  # noqa: F811
    _reg, port = running
    leg = b'{"name":"cell","interface":"rmnet0"}'
    many = b",".join([leg] * (hub.CLIENT_LEG_MAX + 1))
    assert (
        _post(port, "/api/report", b'{"name":"phone","paths":[' + many + b"]}") >= 400
    )
    assert _post(port, "/api/report", b'{"name":"phone","paths":[' + leg + b"]}") == 200
