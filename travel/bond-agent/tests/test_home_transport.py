"""Home-role transport (#2112): construction + a full round trip through it.

The loopback test proved a raw travel<->home Transport pair moves bytes. This
proves the HOME ENTRYPOINT that production will call (build_home_transport)
constructs the role correctly and carries a real payload - so the deployable
runner is exercised, not just the primitive underneath it.
"""

from __future__ import annotations

import math
import socket
import struct
import threading
import time

from zippie.home_transport import HomeTransportConfig, build_home_transport
from zippie.datapath import FLAG_KEEPALIVE, FLAG_KEEPALIVE_REPLY, Frame
from zippie.transport import EPOCH_TAKEOVER_IDLE_S, LinkEndpoint, Transport


def _free_port() -> int:
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


class _RecordingSocket:
    def __init__(self):
        self.sent = []

    def sendto(self, data, addr):
        self.sent.append((data, addr))

    def close(self):
        pass


class _FakeSelector:
    def register(self, *_args):
        pass

    def unregister(self, *_args):
        pass

    def close(self):
        pass


def _whole_second_after(t):
    """A fake clock start on the next whole second after the real one (#409).

    Starting at the real monotonic value, say 31.048761375, makes a later
    `+= 2` step read back as 1.9999999999999964, which is under
    HOME_PROBE_INTERVAL_S, so whether home probed depended on what the real
    clock happened to return. Whole seconds make every step exact.
    """
    return float(math.floor(t) + 1)


def _fake_home():
    sockets = []

    def socket_factory(_device, _bind):
        sock = _RecordingSocket()
        sockets.append(sock)
        return sock

    home = build_home_transport(
        HomeTransportConfig(listen_addr=("127.0.0.1", 51901)),
        socket_factory=socket_factory,
        selector_factory=_FakeSelector,
    )
    return home, sockets


def test_home_role_is_constructed_correctly():
    """One listening link, roam on, wg_peer preset - the three things that make
    home role different from travel."""
    cfg = HomeTransportConfig(
        listen_addr=("127.0.0.1", 51901),
        local_addr=("127.0.0.1", 51831),
        wg_server=("127.0.0.1", 51820),
    )
    t = build_home_transport(cfg)
    try:
        assert t._roam is True
        assert t._wg_peer == ("127.0.0.1", 51820)
        assert len(t._links) == 1
        assert t._links[0].listen == ("127.0.0.1", 51901)
    finally:
        t.close()


def test_full_round_trip_through_the_home_entrypoint():
    """Fake travel transport -> build_home_transport -> fake wg server (echo)
    -> back. Proves the deployable home runner moves a real payload."""
    travel_local = _free_port()
    home_listen = _free_port()
    home_local = _free_port()
    wg_server_port = _free_port()

    cfg = HomeTransportConfig(
        listen_addr=("127.0.0.1", home_listen),
        local_addr=("127.0.0.1", home_local),
        wg_server=("127.0.0.1", wg_server_port),
        reorder_deadline_ms=50,
    )
    home = build_home_transport(cfg)

    travel = Transport(("127.0.0.1", travel_local), reorder_deadline_ms=50)
    travel.add_link(
        LinkEndpoint(
            path_id=0, name="loop", device=None, remote=("127.0.0.1", home_listen), weight=100
        )
    )

    home_thread = threading.Thread(target=home.run, daemon=True)
    travel_thread = threading.Thread(target=travel.run, daemon=True)
    home_thread.start()
    travel_thread.start()

    server = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    server.bind(("127.0.0.1", wg_server_port))
    server.settimeout(5)

    def echo():
        try:
            data, addr = server.recvfrom(65535)
            server.sendto(b"ECHO:" + data, addr)
        except OSError:
            pass

    threading.Thread(target=echo, daemon=True).start()

    client = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    client.bind(("127.0.0.1", 0))
    client.settimeout(5)
    try:
        client.sendto(b"home-entrypoint", ("127.0.0.1", travel_local))
        data, _ = client.recvfrom(65535)
        assert data == b"ECHO:home-entrypoint"
    finally:
        travel.stop()
        home.stop()
        travel_thread.join(timeout=2.0)
        home_thread.join(timeout=2.0)
        client.close()
        server.close()
        assert not travel_thread.is_alive(), (
            f"transport thread {travel_thread.name} still alive after stop"
        )
        assert not home_thread.is_alive(), (
            f"transport thread {home_thread.name} still alive after stop"
        )


def test_home_routes_replies_by_the_arriving_frame_path_id():
    """One home socket must keep distinct return targets for each travel leg."""

    class FakeSocket:
        def __init__(self):
            self.sent = []

        def sendto(self, data, addr):
            self.sent.append((data, addr))

        def close(self):
            pass

    sockets = []

    def socket_factory(_device, _bind):
        sock = FakeSocket()
        sockets.append(sock)
        return sock

    class FakeSelector:
        def register(self, *_args):
            pass

        def unregister(self, *_args):
            pass

        def close(self):
            pass

    home = build_home_transport(
        HomeTransportConfig(
            listen_addr=("127.0.0.1", 51901),
            local_addr=("127.0.0.1", 51831),
            wg_server=("127.0.0.1", 51820),
        ),
        socket_factory=socket_factory,
        selector_factory=FakeSelector,
    )
    try:
        for path_id, source_port in ((3, 40003), (7, 40007)):
            frame = Frame(
                seq=path_id,
                path_id=path_id,
                payload=b"",
                flags=FLAG_KEEPALIVE,
                epoch=10,
            )
            home._on_link_data(frame.pack(), path_id=0, addr=("192.0.2.1", source_port))

        replies = [Frame.unpack(data) for data, _addr in sockets[1].sent]
        assert [reply.path_id for reply in replies] == [3, 7]
        assert [addr for _data, addr in sockets[1].sent] == [
            ("192.0.2.1", 40003),
            ("192.0.2.1", 40007),
        ]
        assert {3, 7}.issubset(home._links), "home did not retain one remote per path id"

        home._ka_sent[0] = {99: 100.0}
        reply = Frame(
            seq=99,
            path_id=7,
            payload=b"",
            flags=FLAG_KEEPALIVE | FLAG_KEEPALIVE_REPLY,
            epoch=10,
        )
        home._on_link_data(reply.pack(), path_id=0, addr=("192.0.2.1", 40007))
        assert home.link_rtt_ms(7) is None
        assert home.link_loss_pct(7) is None
    finally:
        home.close()


def test_home_splits_downstream_packets_across_learned_legs():
    home, sockets = _fake_home()
    try:
        for path_id, source_port in ((3, 40003), (7, 40007)):
            frame = Frame(seq=path_id, path_id=path_id, payload=b"", flags=FLAG_KEEPALIVE, epoch=10)
            home._on_link_data(frame.pack(), path_id=0, addr=("192.0.2.1", source_port))
        sockets[1].sent.clear()

        home.send_keepalives()
        assert {addr for _data, addr in sockets[1].sent} == {
            ("192.0.2.1", 40003),
            ("192.0.2.1", 40007),
        }
        sockets[1].sent.clear()

        for _ in range(200):
            assert home.send_payload(b"short reply") == 1

        targets = [addr for _data, addr in sockets[1].sent]
        assert targets.count(("192.0.2.1", 40003)) >= 50
        assert targets.count(("192.0.2.1", 40007)) >= 50
        assert len(targets) == 200

        for path_id, source_port, rtt_ms in ((3, 40003, 50), (7, 40007, 250)):
            frame = Frame(
                seq=path_id,
                path_id=path_id,
                payload=struct.pack("!H", rtt_ms),
                flags=FLAG_KEEPALIVE,
                epoch=10,
            )
            home._on_link_data(frame.pack(), path_id=0, addr=("192.0.2.1", source_port))
        sockets[1].sent.clear()
        for _ in range(120):
            home.send_payload(b"reply")
        targets = [addr for _data, addr in sockets[1].sent]
        assert targets.count(("192.0.2.1", 40003)) >= 80
        assert targets.count(("192.0.2.1", 40007)) >= 15

        fast, slow = ("192.0.2.1", 40003), ("192.0.2.1", 40007)
        sent = sockets[1].sent
        shed = Frame(seq=8, path_id=7, payload=b"\x00", flags=FLAG_KEEPALIVE, epoch=10)
        home._on_link_data(shed.pack(), path_id=0, addr=slow)
        assert Frame.unpack(sent[-1][0]).is_keepalive_reply
        assert sent[-1][1] == slow
        # A delayed copy of the last 250 ms report must not undo the shed.
        home._on_link_data(frame.pack(), path_id=0, addr=slow)
        assert home.scheduler._paths[7].weight == 0
        assert 7 not in home._peer_rtt
        sent.clear()
        home.send_keepalives()
        probe = _keepalive_probes(sent, slow)[-1]
        reply = Frame(probe.seq, 7, b"", FLAG_KEEPALIVE | FLAG_KEEPALIVE_REPLY, epoch=10)
        home._on_link_data(reply.pack(), path_id=0, addr=slow)
        assert home.link_rtt_ms(7) is not None
        sent.clear()
        for _ in range(120):
            assert home.send_payload(b"reply") == 1
        assert [addr for _, addr in sent] == [fast] * 120

        home.set_link_health(3, False)
        _assert_downstream_targets(home, sent, {slow})
        home.set_link_health(3, True)
        _assert_downstream_targets(home, sent, {fast})
        for seq, hint in ((9, b""), (10, struct.pack("!H", 250))):
            request = Frame(seq, 7, hint, FLAG_KEEPALIVE, epoch=10)
            home._on_link_data(request.pack(), path_id=0, addr=slow)
            _assert_downstream_targets(home, sent, {fast, slow})
        # A bare probe ends a shed. On a leg in use it says nothing, and the share
        # that its slow round trip earned it stays.
        share = home.scheduler._paths[7].weight
        assert share == 20
        request = Frame(11, 7, b"", FLAG_KEEPALIVE, epoch=10)
        home._on_link_data(request.pack(), path_id=0, addr=slow)
        assert home.scheduler._paths[7].weight == share
    finally:
        home.close()


def _assert_downstream_targets(home, sent, expected):
    sent.clear()
    for _ in range(40):
        assert home.send_payload(b"bulk" * 100) == 1
    assert {addr for _data, addr in sent} == expected


def _keepalive_probes(sent, target):
    probes = []
    for data, addr in sent:
        if addr == target:
            frame = Frame.unpack(data)
            if frame.flags == FLAG_KEEPALIVE:
                probes.append(frame)
    return probes


def test_home_stands_down_a_silent_leg_and_recovers_when_it_returns():
    home, sockets = _fake_home()
    now = [_whole_second_after(home._clock())]
    home._clock = lambda: now[0]
    sources = {3: ("192.0.2.1", 40003), 7: ("192.0.2.1", 40007)}

    def arrive(path_id):
        frame = Frame(seq=path_id, path_id=path_id, payload=b"", flags=FLAG_KEEPALIVE, epoch=10)
        home._on_link_data(frame.pack(), path_id=0, addr=sources[path_id])

    try:
        arrive(3)
        arrive(7)
        now[0] += 31
        arrive(7)
        home.tick()
        _assert_downstream_targets(home, sockets[1].sent, {sources[7]})

        arrive(3)
        _assert_downstream_targets(home, sockets[1].sent, set(sources.values()))

        for _ in range(5):
            now[0] += 2
            arrive(3)
            arrive(7)
            sockets[1].sent.clear()
            home.tick()
            probes = _keepalive_probes(sockets[1].sent, sources[7])
            assert probes, "home did not probe the downstream path"
            probe3 = next(iter(_keepalive_probes(sockets[1].sent, sources[3])))
            reply = Frame(
                seq=probes[-1].seq,
                path_id=7,
                payload=b"",
                flags=FLAG_KEEPALIVE | FLAG_KEEPALIVE_REPLY,
                epoch=10,
            )
            home._on_link_data(reply.pack(), path_id=0, addr=sources[7])

        _assert_downstream_targets(home, sockets[1].sent, {sources[7]})

        arrive(3)
        sockets[1].sent.clear()
        assert home.send_payload(b"reply") == 1
        assert sockets[1].sent[0][1] == sources[7]

        reply = Frame(
            seq=probe3.seq,
            path_id=3,
            payload=b"",
            flags=FLAG_KEEPALIVE | FLAG_KEEPALIVE_REPLY,
            epoch=10,
        )
        home._on_link_data(reply.pack(), path_id=0, addr=sources[3])
        _assert_downstream_targets(home, sockets[1].sent, set(sources.values()))
    finally:
        home.close()


def test_home_keeps_sending_downstream_until_the_far_end_answers_a_probe():
    """#334: probe silence proves nothing before the far end has answered once.

    A travel end still holding the previous home epoch drops every keepalive
    from a restarted home. If home stood the path down for that, it would drop
    the downstream data frame that lets travel adopt the new epoch, and the
    bond would deadlock. Live 2026-10-18 to 10-25, home sent 0 downstream bytes.
    """
    home, sockets = _fake_home()
    now = [_whole_second_after(home._clock())]
    home._clock = lambda: now[0]
    source = ("192.0.2.1", 40003)

    def arrive():
        frame = Frame(seq=1, path_id=3, payload=b"", flags=FLAG_KEEPALIVE, epoch=10)
        home._on_link_data(frame.pack(), path_id=0, addr=source)

    try:
        arrive()
        # Far past HOME_STANDDOWN_S with every probe unanswered, while the
        # path keeps delivering upstream frames.
        for _ in range(10):
            now[0] += 2
            arrive()
            home.tick()
        assert len(_keepalive_probes(sockets[1].sent, source)) >= 3
        _assert_downstream_targets(home, sockets[1].sent, {source})
    finally:
        home.close()


def test_home_stands_down_an_unanswering_path_once_the_far_end_has_answered():
    """The #293 stand-down still applies after the far end proves it answers."""
    home, sockets = _fake_home()
    now = [_whole_second_after(home._clock())]
    home._clock = lambda: now[0]
    sources = {3: ("192.0.2.1", 40003), 7: ("192.0.2.1", 40007)}

    def arrive(path_id):
        frame = Frame(seq=1, path_id=path_id, payload=b"", flags=FLAG_KEEPALIVE, epoch=10)
        home._on_link_data(frame.pack(), path_id=0, addr=sources[path_id])

    try:
        arrive(3)
        arrive(7)
        sockets[1].sent.clear()
        home.send_keepalives()
        probe = _keepalive_probes(sockets[1].sent, sources[3])[-1]
        reply = Frame(
            seq=probe.seq,
            path_id=3,
            payload=b"",
            flags=FLAG_KEEPALIVE | FLAG_KEEPALIVE_REPLY,
            epoch=10,
        )
        home._on_link_data(reply.pack(), path_id=0, addr=sources[3])

        # Path 3 keeps answering; path 7 keeps sending upstream but never
        # answers a probe.
        for _ in range(5):
            now[0] += 2
            arrive(3)
            arrive(7)
            sockets[1].sent.clear()
            home.tick()
            probe = _keepalive_probes(sockets[1].sent, sources[3])[-1]
            reply = Frame(
                seq=probe.seq,
                path_id=3,
                payload=b"",
                flags=FLAG_KEEPALIVE | FLAG_KEEPALIVE_REPLY,
                epoch=10,
            )
            home._on_link_data(reply.pack(), path_id=0, addr=sources[3])

        _assert_downstream_targets(home, sockets[1].sent, {sources[3]})
    finally:
        home.close()


def _run_home_session(home_listen, wg_server_port, travel_local, travel, client, server, payload):
    """One home lifetime: fresh transport, fresh epoch. Returns echoes."""
    home, home_thread = _start_home(home_listen, wg_server_port)
    got = []
    try:
        # Upstream frames only, for well past the stand-down window: home
        # learns the leg and probes it, and travel (on the old epoch) drops
        # every probe. A real travel end sends keepalives every 2 s and a
        # WireGuard handshake only every 5 s, so this order is the live one.
        for _ in range(6):
            travel.send_keepalives()
            time.sleep(0.02)
        deadline = time.monotonic() + 1.5
        while time.monotonic() < deadline and not got:
            client.sendto(payload, ("127.0.0.1", travel_local))
            try:
                data, addr = server.recvfrom(65535)
                server.sendto(data, addr)  # the fake wg server echoes
            except socket.timeout:
                pass
            try:
                got.append(client.recvfrom(65535)[0])
            except socket.timeout:
                pass
    finally:
        _stop_home(home, home_thread)
    return got


def _poll_keepalive_refresh(travel, timeout_s=2.0, fresh_age_s=0.05):
    """Send keepalives until leg 0's receive age refreshes below fresh_age_s."""
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        travel.send_keepalives()
        age = travel.link_rx_age_s(0)
        if age is not None and age < fresh_age_s:
            return
        time.sleep(0.01)


def test_a_restarted_home_gets_through_to_a_travel_end_on_the_old_epoch(monkeypatch):
    """#334 end to end: the mirror of the restarted-travel loopback test.

    One long-lived travel transport, two home lifetimes. The second home has a
    new epoch that travel refuses on keepalives, so home's probes go unanswered
    well past the stand-down window. Downstream data must still reach travel,
    or travel never adopts the new epoch and the bond carries nothing.
    """
    import zippie.transport as transport_mod

    # Shrink the stand-down clock so the test waits well past it in under a
    # second. Both names are read at call time.
    monkeypatch.setattr(transport_mod, "HOME_PROBE_INTERVAL_S", 0.02)
    monkeypatch.setattr(transport_mod, "HOME_STANDDOWN_S", 0.06)

    home_listen, travel_local, wg_server_port = _free_port(), _free_port(), _free_port()
    travel = Transport(
        ("127.0.0.1", travel_local), reorder_deadline_ms=50, epoch_takeover_idle_s=0.05
    )
    travel.add_link(
        LinkEndpoint(
            path_id=0, name="leg", device=None, remote=("127.0.0.1", home_listen), weight=100
        )
    )
    travel_thread = threading.Thread(target=travel.run, daemon=True)
    travel_thread.start()

    server = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    server.bind(("127.0.0.1", wg_server_port))
    server.settimeout(0.02)
    client = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    client.bind(("127.0.0.1", 0))
    client.settimeout(0.02)

    try:
        assert _run_home_session(
            home_listen, wg_server_port, travel_local, travel, client, server, b"home-one"
        ), "baseline home session never echoed back"
        # Travel's stream must go quiet past its takeover window before a new
        # epoch is believed, exactly as a real pod restart leaves it.
        time.sleep(0.08)
        assert _run_home_session(
            home_listen, wg_server_port, travel_local, travel, client, server, b"home-two"
        ), (
            "a restarted home never reached a travel end on the old epoch: "
            "home stood every path down on probes travel was refusing"
        )
    finally:
        travel.stop()
        travel_thread.join(timeout=2.0)
        server.close()
        client.close()
        assert not travel_thread.is_alive(), (
            f"transport thread {travel_thread.name} still alive after stop"
        )


def _start_home(home_listen, wg_server_port):
    home = build_home_transport(
        HomeTransportConfig(
            listen_addr=("127.0.0.1", home_listen),
            local_addr=("127.0.0.1", _free_port()),
            wg_server=("127.0.0.1", wg_server_port),
            reorder_deadline_ms=50,
        )
    )
    thread = threading.Thread(target=home.run, daemon=True)
    thread.start()
    return home, thread


def _stop_home(home, thread):
    home.stop()
    thread.join(timeout=2.0)
    home.close()
    assert not thread.is_alive(), f"transport thread {thread.name} still alive after stop"


def test_travel_hears_a_restarted_home_on_keepalives_alone():
    """#334 second live failure: travel up, then home restarts.

    The travel agent judges a leg by whether frames come back, and once every
    leg reads silent it withdraws the bonded route, so no tunnel data crosses
    again. A restarted home's wg server only answers, so home sends no data
    either. Travel must therefore accept the new home epoch from the replies
    to its own probes, or the leg stays silent forever. Live 2026-10-25: home
    restarted at 09:10:32 ET and travel withdrew the route at 09:11:02.
    """
    home_listen, travel_local, wg_server_port = _free_port(), _free_port(), _free_port()
    travel = Transport(
        ("127.0.0.1", travel_local), reorder_deadline_ms=50, epoch_takeover_idle_s=0.05
    )
    travel.add_link(
        LinkEndpoint(
            path_id=0, name="leg", device=None, remote=("127.0.0.1", home_listen), weight=100
        )
    )
    travel_thread = threading.Thread(target=travel.run, daemon=True)
    travel_thread.start()

    home, home_thread = _start_home(home_listen, wg_server_port)
    try:
        baseline_deadline = time.monotonic() + 5.0
        while travel.link_rtt_ms(0) is None and time.monotonic() < baseline_deadline:
            travel.send_keepalives()
            time.sleep(0.01)
        assert travel.link_rtt_ms(0) is not None, "baseline: the first home never answered"
    finally:
        _stop_home(home, home_thread)

    # Home is gone longer than travel's takeover window, as a pod restart is.
    time.sleep(0.08)
    home, home_thread = _start_home(home_listen, wg_server_port)
    try:
        rejected_before = travel.stats.unauthenticated
        _poll_keepalive_refresh(travel)
        age = travel.link_rx_age_s(0)
        assert age is not None and age < 0.2, (
            "travel still reads the leg as silent: it refused every probe reply "
            "from the restarted home"
        )
        assert travel.stats.unauthenticated - rejected_before <= 1
    finally:
        _stop_home(home, home_thread)
        travel.stop()
        travel_thread.join(timeout=2.0)
        assert not travel_thread.is_alive(), (
            f"transport thread {travel_thread.name} still alive after stop"
        )


def test_only_a_reply_to_an_outstanding_probe_claims_a_restart():
    """An unsolicited keepalive, or a reply naming a probe this end never
    sent, still cannot move a quiet stream to a new epoch."""
    t = Transport(
        ("127.0.0.1", 0),
        epoch_takeover_idle_s=0.0,
        socket_factory=lambda *_: _RecordingSocket(),
        selector_factory=_FakeSelector,
    )
    try:
        t._peer_epoch = 10
        t._last_good_frame = None
        t._ka_sent[0] = {41: t._clock()}
        stranger = Frame(seq=41, path_id=0, payload=b"", flags=FLAG_KEEPALIVE, epoch=99)
        assert not t._pass_epoch_gate(stranger, 0)
        unknown = Frame(
            seq=42, path_id=0, payload=b"", flags=FLAG_KEEPALIVE | FLAG_KEEPALIVE_REPLY, epoch=99
        )
        assert not t._pass_epoch_gate(unknown, 0)
        assert not t._pass_epoch_gate(
            Frame(
                seq=41,
                path_id=0,
                payload=b"",
                flags=FLAG_KEEPALIVE | FLAG_KEEPALIVE_REPLY,
                epoch=99,
            ),
            1,
        )
        assert t._peer_epoch == 10
        answer = Frame(
            seq=41, path_id=0, payload=b"", flags=FLAG_KEEPALIVE | FLAG_KEEPALIVE_REPLY, epoch=99
        )
        assert t._pass_epoch_gate(answer, 0)
        assert t._peer_epoch == 99
    finally:
        t.close()


def _establish_answered_home_leg(home, sent, path_id, addr, epoch):
    """Bring up a home logical leg and answer one home probe on it."""
    upstream = Frame(
        seq=1,
        path_id=path_id,
        payload=struct.pack("!H", 40),
        flags=FLAG_KEEPALIVE,
        epoch=epoch,
    )
    home._on_link_data(upstream.pack(), path_id=0, addr=addr)
    sent.clear()
    home.send_keepalives()
    probe = _keepalive_probes(sent, addr)[-1]
    reply = Frame(
        seq=probe.seq,
        path_id=path_id,
        payload=b"",
        flags=FLAG_KEEPALIVE | FLAG_KEEPALIVE_REPLY,
        epoch=epoch,
    )
    home._on_link_data(reply.pack(), path_id=0, addr=addr)


def _drive_home_probe_outage(home, now, steps):
    """Advance fake clock in 2 s steps without upstream frames so probes go overdue."""
    for _ in range(steps):
        now[0] += 2.0
        home.tick()


def _assert_immediate_downstream_delivery(home, sent, expected_addr):
    sent.clear()
    assert home.send_payload(b"reply") == 1
    assert sent[0][1] == expected_addr
    assert home.stats.no_path == 0


def _verify_epoch_adoption_recovery(initial_addr, restart_addr):
    home, sockets = _fake_home()
    now = [_whole_second_after(home._clock())]
    home._clock = lambda: now[0]
    try:
        _establish_answered_home_leg(home, sockets[1].sent, 3, initial_addr, epoch=10)
        _drive_home_probe_outage(home, now, 4)
        assert home._home_probe_overdue(3)

        restarted = Frame(seq=1, path_id=3, payload=b"wg-handshake", flags=0, epoch=11)
        home._on_link_data(restarted.pack(), path_id=0, addr=restart_addr)
        assert not home._home_probe_overdue(3)
        _assert_immediate_downstream_delivery(home, sockets[1].sent, restart_addr)
    finally:
        home.close()


def test_home_roam_clears_stale_probe_state_after_outage():
    """NAT rebinding after a >= 6 s outage clears stale probes and restores health immediately."""
    home, sockets = _fake_home()
    now = [_whole_second_after(home._clock())]
    home._clock = lambda: now[0]
    old_addr = ("198.51.100.10", 40003)
    new_addr = ("203.0.113.20", 41003)
    try:
        _establish_answered_home_leg(home, sockets[1].sent, 3, old_addr, epoch=10)
        _drive_home_probe_outage(home, now, 4)
        assert home._home_probe_overdue(3)

        roamed = Frame(seq=2, path_id=3, payload=b"wg-data", flags=0, epoch=10)
        home._on_link_data(roamed.pack(), path_id=0, addr=new_addr)
        assert not home._home_probe_overdue(3)
        _assert_immediate_downstream_delivery(home, sockets[1].sent, new_addr)
    finally:
        home.close()


def test_home_epoch_adoption_clears_stale_probe_state():
    """Peer restart after an outage clears stale probes on both same and new NAT addresses."""
    same_addr = ("198.51.100.10", 40003)
    new_addr = ("203.0.113.20", 41003)
    _verify_epoch_adoption_recovery(same_addr, same_addr)
    _verify_epoch_adoption_recovery(same_addr, new_addr)


def test_a_restarted_router_gets_nothing_on_a_leg_it_has_not_used_yet():
    """The router's old sockets died with it. A leg it has not spoken on since still
    has the address of one, so home sends nothing there until the leg is heard."""
    home, sockets = _fake_home()
    sent = sockets[1].sent
    now = [_whole_second_after(home._clock())]
    home._clock = lambda: now[0]
    old_leg, new_leg = ("198.51.100.10", 40001), ("198.51.100.10", 51001)
    old_other, new_other = ("203.0.113.20", 40002), ("203.0.113.20", 51002)
    try:
        _establish_answered_home_leg(home, sent, 1, old_leg, epoch=10)
        _establish_answered_home_leg(home, sent, 2, old_other, epoch=10)
        _assert_downstream_targets(home, sent, {old_leg, old_other})

        # The earliest moment at which home follows a restart.
        now[0] += EPOCH_TAKEOVER_IDLE_S + 0.1
        home.tick()
        back = Frame(seq=0, path_id=1, payload=b"wg-handshake", epoch=11)
        home._on_link_data(back.pack(), path_id=0, addr=new_leg)
        _assert_downstream_targets(home, sent, {new_leg})

        other = Frame(seq=1, path_id=2, payload=b"wg-data", epoch=11)
        home._on_link_data(other.pack(), path_id=0, addr=new_other)
        _assert_downstream_targets(home, sent, {new_leg, new_other})
    finally:
        home.close()


def _assert_path_pruned(home, path_id):
    assert path_id not in home._links
    assert path_id not in home.scheduler._paths
    assert path_id not in home._ka_sent
    assert path_id not in home._ka_loss
    assert path_id not in home._peer_rtt


def _keep_home_leg_active(home, sent, path_id, addr, seq, epoch):
    keepalive = Frame(seq=seq, path_id=path_id, payload=b"", flags=FLAG_KEEPALIVE, epoch=epoch)
    home._on_link_data(keepalive.pack(), path_id=0, addr=addr)
    sent.clear()
    home.tick()
    probes = _keepalive_probes(sent, addr)
    if probes:
        reply = Frame(
            seq=probes[-1].seq,
            path_id=path_id,
            payload=b"",
            flags=FLAG_KEEPALIVE | FLAG_KEEPALIVE_REPLY,
            epoch=epoch,
        )
        home._on_link_data(reply.pack(), path_id=0, addr=addr)


def test_home_prunes_silent_retired_logical_links():
    """Silent logical links are skipped in probes, pruned after 60 s, and recreate on return."""
    home, sockets = _fake_home()
    now = [_whole_second_after(home._clock())]
    home._clock = lambda: now[0]
    retired_addr = ("198.51.100.10", 40003)
    active_addr = ("198.51.100.11", 40007)
    returned_addr = ("203.0.113.30", 42003)
    try:
        _establish_answered_home_leg(home, sockets[1].sent, 3, retired_addr, epoch=10)
        _establish_answered_home_leg(home, sockets[1].sent, 7, active_addr, epoch=10)

        for step in range(7):
            now[0] += 10.0
            _keep_home_leg_active(home, sockets[1].sent, 7, active_addr, step + 2, epoch=10)

        _assert_path_pruned(home, 3)
        assert 0 in home._links and 0 in home._socks

        sockets[1].sent.clear()
        home.send_keepalives()
        assert not _keepalive_probes(sockets[1].sent, retired_addr)
        assert _keepalive_probes(sockets[1].sent, active_addr)

        returned = Frame(seq=99, path_id=3, payload=b"back", flags=0, epoch=10)
        home._on_link_data(returned.pack(), path_id=0, addr=returned_addr)
        assert 3 in home._links
        assert home._links[3].remote == returned_addr
        _assert_downstream_targets(home, sockets[1].sent, {active_addr, returned_addr})
        sockets[1].sent.clear()
        for _ in range(40):
            home.send_payload(b"small")
        assert {addr for _data, addr in sockets[1].sent} == {active_addr}, (
            "small packets stay on the leg whose round trip is known"
        )
    finally:
        home.close()


def _healthy_path_ids(home):
    ids = []
    for path in home.scheduler.healthy_paths:
        ids.append(path.path_id)
    return ids


def _assert_roamed_path_send_and_probe(home, sent, path_id, addr):
    sent.clear()
    assert home.send_payload(b"reply" * 100) == 1
    assert len(sent) == 1
    assert sent[0][1] == addr
    assert Frame.unpack(sent[0][0]).path_id == path_id

    sent.clear()
    home.send_keepalives()
    probes = _keepalive_probes(sent, addr)
    assert any(probe.path_id == path_id for probe in probes)


def test_home_roam_stores_new_path_matching_path0_remote():
    """A new roamed path sharing path 0's remote must be stored, probed, and liveness-checked."""
    home, sockets = _fake_home()
    now = [_whole_second_after(home._clock())]
    home._clock = lambda: now[0]
    addr = ("198.51.100.1", 40000)
    try:
        frame0 = Frame(seq=1, path_id=0, payload=b"up0", flags=0, epoch=10)
        home._on_link_data(frame0.pack(), path_id=0, addr=addr)
        home.set_link_health(0, False)

        frame1 = Frame(seq=2, path_id=1, payload=b"up1", flags=0, epoch=10)
        home._on_link_data(frame1.pack(), path_id=0, addr=addr)

        assert 1 in home._links
        assert home._links[1].remote == addr
        assert 1 in _healthy_path_ids(home)
        _assert_roamed_path_send_and_probe(home, sockets[1].sent, 1, addr)

        now[0] += 31.0
        home.tick()
        assert 1 not in _healthy_path_ids(home)
    finally:
        home.close()


def test_home_roam_without_path0_template_is_noop():
    """Without path 0 as a template, _roam_link does not mutate _links or scheduler."""
    home, _sockets = _fake_home()
    try:
        home._links.pop(0)
        home._roam_link(1, ("198.51.100.1", 40000))
        assert 1 not in home._links
        assert 1 not in home.scheduler._paths
    finally:
        home.close()


def test_home_roam_path1_matching_initial_path0_placeholder_remote():
    """Path 1 arriving from path 0's initial placeholder address still gets its own link entry."""
    home, sockets = _fake_home()
    placeholder_addr = ("127.0.0.1", 51901)
    try:
        home.set_link_health(0, False)
        frame1 = Frame(seq=1, path_id=1, payload=b"up1", flags=0, epoch=10)
        home._on_link_data(frame1.pack(), path_id=0, addr=placeholder_addr)

        assert 1 in home._links
        assert home._links[1].remote == placeholder_addr
        _assert_immediate_downstream_delivery(home, sockets[1].sent, placeholder_addr)
    finally:
        home.close()


def test_home_witness_reporter_sends_authenticated_received_deltas_and_handles_failure(tmp_path):
    """#707: home transport pushes per-interval accepted received deltas (excluding
    unauthenticated wrong-epoch sprays) to the hub with its bearer token, and
    returns False without raising when the hub is unreachable or refuses."""
    import json
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    import pytest

    from zippie.home_transport import HomeWitnessReporter

    received_requests: list[tuple[str | None, dict]] = []
    status_code = [200]

    class _Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            pass

        def do_POST(self):  # noqa: N802
            length = int(self.headers.get("Content-Length") or 0)
            body = json.loads(self.rfile.read(length))
            received_requests.append((self.headers.get("Authorization"), body))
            self.send_response(status_code[0])
            self.send_header("Content-Length", "2")
            self.end_headers()
            self.wfile.write(b"{}")

    srv = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    srv.daemon_threads = True
    threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()
    url = f"http://127.0.0.1:{srv.server_address[1]}/api/home-witness"

    token_file = tmp_path / "token"
    token_file.write_text("secret-hub-token\n", encoding="utf-8")
    token_file.chmod(0o400)

    try:
        # Invalid URL scheme is refused up front.
        with pytest.raises(ValueError):
            HomeWitnessReporter("file:///etc/passwd", str(token_file), "travel-router")

        reporter = HomeWitnessReporter(url, str(token_file), "travel-router", timeout_s=2.0)

        # First interval: 4882 accepted packets received (5 unauthenticated excluded), 2499 sent.
        assert (
            reporter.send({"transport": {"received": 4887, "unauthenticated": 5, "sent": 2499}})
            is True
        )
        # Second interval: 35935 more accepted packets received, 29162 more sent.
        assert (
            reporter.send(
                {
                    "transport": {
                        "received": 4887 + 35935,
                        "unauthenticated": 5,
                        "sent": 2499 + 29162,
                    }
                }
            )
            is True
        )
        # Third interval: only unauthenticated spray arrived (100 frames), 0 accepted -> reports received=0.
        assert (
            reporter.send(
                {
                    "transport": {
                        "received": 4887 + 35935 + 100,
                        "unauthenticated": 105,
                        "sent": 2499 + 29162 + 500,
                    }
                }
            )
            is True
        )

        assert received_requests == [
            (
                "Bearer secret-hub-token",
                {"router": "travel-router", "received": 4882, "sent": 2499},
            ),
            (
                "Bearer secret-hub-token",
                {"router": "travel-router", "received": 35935, "sent": 29162},
            ),
            ("Bearer secret-hub-token", {"router": "travel-router", "received": 0, "sent": 500}),
        ]

        # Non-2xx response returns False without raising.
        status_code[0] = 401
        assert (
            reporter.send(
                {
                    "transport": {
                        "received": 4887 + 35935 + 100,
                        "unauthenticated": 105,
                        "sent": 2499 + 29162 + 500,
                    }
                }
            )
            is False
        )

        # Missing token file returns False without raising.
        missing = HomeWitnessReporter(
            url, str(tmp_path / "missing"), "travel-router", timeout_s=2.0
        )
        assert (
            missing.send({"transport": {"received": 10, "unauthenticated": 0, "sent": 10}}) is False
        )
    finally:
        srv.shutdown()
        srv.server_close()

    # Closed server -> returns False without raising.
    assert (
        reporter.send(
            {
                "transport": {
                    "received": 4887 + 35935 + 100,
                    "unauthenticated": 105,
                    "sent": 2499 + 29162 + 500,
                }
            }
        )
        is False
    )


def test_a_damaged_token_file_costs_one_push_and_never_the_reporting_thread(tmp_path):
    """#707: send() runs unguarded on the thread that also logs stats and load."""
    from zippie.home_transport import HomeWitnessReporter

    token_file = tmp_path / "token"
    reporter = HomeWitnessReporter("http://127.0.0.1:1/api/home-witness", str(token_file))
    stats = {"transport": {"received": 10, "unauthenticated": 0, "sent": 5}}
    for damaged in (
        b"\xff\xfe\x80",
        b"first\nsecond",
        "t\u00f6ken".encode(),
        b"a\x00b",
        b"",
        b"\n",
    ):
        token_file.write_bytes(damaged)
        assert reporter.send(stats) is False, damaged
