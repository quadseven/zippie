"""A relay phone's Wi-Fi is kept awake while its leg is in use (#699).

Driven at the datapath seam: a real Transport on fake sockets and a fake clock,
with the waker reading it as the agent wires it.
"""

from __future__ import annotations

import logging
import socket
import struct
import threading

import pytest

from zippie import relay_wake
from zippie.agent import PACKET_PROVE_ROUND_BYTES, BondAgent
from zippie.config import parse_config
from zippie.datapath import FLAG_KEEPALIVE, FLAG_KEEPALIVE_REPLY, Frame
from zippie.datapath_port import PythonDatapath
from zippie.models import PathState, PolicyConfig
from zippie.relay_wake import ClientActivity, RelayWaker, WakeLeg, echo_request, wake_settings
from zippie.transport import LinkEndpoint, Transport

PHONE = WakeLeg(1, "phone-a", "192.0.2.21", "br-lan")
OTHER = WakeLeg(2, "phone-b", "192.0.2.22", "br-lan")
RELAY_PORT = 51999
STEP = 0.005  # the fake clock's resolution, finer than any interval under test


class _Clock:
    def __init__(self):
        self.t = 100.0

    def __call__(self):
        return self.t


class _Sock:
    """A link socket: records what was sent, hands back what was delivered."""

    def __init__(self):
        self.sent = []
        self.inbox = []

    def sendto(self, data, addr):
        self.sent.append((data, addr))
        return len(data)

    def recvfrom(self, _size):
        if not self.inbox:
            raise BlockingIOError()
        return self.inbox.pop(0)

    def close(self):
        pass


class _Selector:
    def __init__(self):
        self.keys = {}

    def register(self, fileobj, _events, data):
        self.keys[id(fileobj)] = type("Key", (), {"fileobj": fileobj, "data": data})()

    def unregister(self, fileobj):
        self.keys.pop(id(fileobj), None)

    def select(self, _timeout=0):
        return [(key, 1) for key in list(self.keys.values()) if key.fileobj.inbox]


class _EchoSock:
    def __init__(self, bench, device):
        self.bench, self.device, self.closed = bench, device, False

    def sendto(self, data, addr):
        if self.bench.fail:
            raise OSError(101, "Network is unreachable")
        self.bench.wakes.append((round(self.bench.clock.t - 100.0, 3), data, addr, self.device))

    def close(self):
        self.closed = True


class _Bench:
    """A bond with two relay phones, a clock, and optionally a waker."""

    def __init__(self, *, legs=(PHONE,), waker=True, interval_s=0.05, idle_after_s=30.0):
        self.clock = _Clock()
        self.socks = []
        self.wakes = []
        self.echo_socks = []
        self.fail = False
        self.rounds = 0
        self.passes = 0
        self.transport = Transport(
            ("127.0.0.1", 0),
            socket_factory=self._link_socket,
            selector_factory=_Selector,
            _clock=self.clock,
            epoch=7,
        )
        for leg in (PHONE, OTHER):
            self.transport.add_link(
                LinkEndpoint(leg.path_id, leg.name, leg.device, (leg.host, RELAY_PORT))
            )
        self.waker = None
        if waker:
            self.waker = RelayWaker(
                PythonDatapath(self.transport),
                interval_s=interval_s,
                idle_after_s=idle_after_s,
                check_rounds=lambda: self.rounds,
                check_round_bytes=PACKET_PROVE_ROUND_BYTES,
                open_socket=self._echo_socket,
                clock=self.clock,
            )
            self.waker.set_legs(legs)
        self.next_pass = self.clock.t

    def _link_socket(self, _device, _bind=None):
        self.socks.append(_Sock())
        return self.socks[-1]

    def _echo_socket(self, device):
        self.echo_socks.append(_EchoSock(self, device))
        return self.echo_socks[-1]

    def link_sock(self, leg):
        return self.transport._socks[leg.path_id]

    def client_data(self, size=1400):
        """One encrypted client datagram handed over by WireGuard."""
        self.transport.send_payload(b"\x04\x00\x00\x00" + bytes(size + 28))

    def answer(self, leg):
        """The phone's leg answers every probe it has been sent and not answered."""
        sock = self.link_sock(leg)
        for wire, _addr in list(sock.sent):
            frame = Frame.unpack(wire)
            if frame.flags == FLAG_KEEPALIVE:
                reply = Frame(
                    seq=frame.seq,
                    path_id=leg.path_id,
                    payload=b"",
                    flags=FLAG_KEEPALIVE | FLAG_KEEPALIVE_REPLY,
                    epoch=9,
                )
                sock.inbox.append((reply.pack(), (leg.host, RELAY_PORT)))
        sock.sent.clear()

    def run(self, seconds, each=lambda tick: None):
        """Advance the clock, letting the waker pass whenever it asked to."""
        for tick in range(round(seconds / STEP)):
            each(tick)
            if self.waker and self.clock.t >= self.next_pass - 1e-9:
                self.passes += 1
                self.next_pass = self.clock.t + self.waker.step()
            # Rounded, or the drift of 5 ms added thousands of times moves a pass.
            self.clock.t = round(self.clock.t + STEP, 3)

    def in_use(self):
        """Client traffic has just been seen, and every leg has been heard."""
        self.run(0.5)
        for _ in range(10):
            self.client_data()
        self.run(0.5)
        assert self.waker._activity.idle_for_s(self.clock.t) < 1.0
        self.wakes.clear()


def _gaps(times):
    return [round(times[i + 1] - times[i], 3) for i in range(len(times) - 1)]


def test_a_quiet_relay_leg_gets_a_wake_packet_every_interval():
    bench = _Bench()
    bench.in_use()
    bench.passes = 0
    bench.run(2.0)
    # The ticket: one about every 50 ms, so 40 in 2 s.
    assert 39 <= len(bench.wakes) <= 41
    assert set(_gaps([t for t, *_ in bench.wakes])) == {0.05}
    # One thread wakeup per packet: on a small router the wakeups are the cost.
    assert bench.passes == len(bench.wakes)


@pytest.mark.parametrize("offset", [1, 4, 5, 6, 9])
def test_no_gap_is_longer_than_the_interval_wherever_other_traffic_falls(offset):
    """Counting passes alone would let a gap reach twice the interval, which is
    where one of the measured phones was asleep again."""
    bench = _Bench(legs=(PHONE,))
    bench.in_use()
    sock = bench.link_sock(PHONE)
    seen = []

    def traffic(tick):
        if tick % 37 == offset:  # 185 ms apart, so it drifts across the passes
            bench.transport._send_on(PHONE.path_id, b"frame")

    sock.sent.clear()
    original = sock.sendto
    sock.sendto = lambda data, addr: (seen.append(bench.clock.t - 100.0), original(data, addr))
    bench.run(3.0, traffic)
    times = sorted(seen + [t for t, *_ in bench.wakes])
    assert len(seen) in (16, 17)
    # The interval, plus the fake clock's own resolution.
    assert max(_gaps(times)) <= 0.05 + STEP


def test_a_leg_with_its_own_traffic_gets_no_wake_packet():
    bench = _Bench(legs=(PHONE, OTHER))
    bench.in_use()
    # Every 20 ms on one phone only.
    bench.run(
        2.0,
        lambda tick: tick % 4 == 0 and bench.transport._send_on(PHONE.path_id, b"frame"),
    )
    hosts = [addr[0] for _t, _data, addr, _device in bench.wakes]
    assert hosts.count(PHONE.host) <= 1, "a busy phone was sent wake packets"
    assert 39 <= hosts.count(OTHER.host) <= 41, "the quiet phone must still get its own"


def test_the_wake_packet_is_an_echo_request_to_the_phone():
    # Worked by hand from RFC 792 and RFC 1071: type 8, code 0, id 0x1234,
    # sequence 1. 0x0800 + 0x1234 + 0x0001 = 0x1A35, complement 0xE5CA.
    assert echo_request(0x1234, 1) == bytes.fromhex("0800e5ca12340001")
    # A sum that carries: 0x0800 + 0xFFFF + 0xFFFF = 0x207FE, folded 0x0800,
    # complement 0xF7FF.
    assert echo_request(0xFFFF, 0xFFFF) == bytes.fromhex("0800f7ffffffffff")

    bench = _Bench()
    bench.in_use()
    bench.run(0.2)
    _t, data, addr, device = bench.wakes[0]
    assert (data[:2], len(data), addr, device) == (b"\x08\x00", 8, ("192.0.2.21", 0), "br-lan")


def test_nothing_extra_reaches_the_relay_port():
    """A relay forwards every datagram on its port over cellular, so one extra
    here is mobile data spent."""
    bench = _Bench()
    bench.in_use()
    for sock in bench.socks:
        sock.sent.clear()
    bench.run(5.0)
    assert len(bench.wakes) >= 95
    assert [sock.sent for sock in bench.socks] == [[], [], []]
    assert len(bench.echo_socks) == 1


def test_wake_packets_stop_after_the_idle_cut_off_and_resume_with_traffic():
    bench = _Bench()
    bench.run(3.0)
    assert bench.wakes == [], "nobody has used the bond yet"

    bench.in_use()
    # Heard throughout, so only the idle cut-off can stop it.
    bench.run(60.0, lambda tick: bench.transport._link_rx.update({PHONE.path_id: bench.clock.t}))
    last = bench.wakes[-1][0]
    assert 30.0 <= last <= 35.0

    bench.wakes.clear()
    for _ in range(10):
        bench.client_data()
    bench.run(1.0)
    assert bench.wakes, "client traffic did not wake the phone again"


def _delivery_check(bench):
    """One prover round, all of it answered: 96 and 1216 bytes each way."""
    bench.rounds += 1
    for size in (96, 1216):
        bench.client_data(size)
        bench.transport.stats.client_payload_rx_bytes += size


def test_the_delivery_check_alone_does_not_hold_a_phone_awake():
    bench = _Bench()

    def every_five_seconds(tick):
        bench.transport._link_rx[PHONE.path_id] = bench.clock.t
        if tick % 1000 == 200:
            _delivery_check(bench)

    bench.run(60.0, every_five_seconds)
    assert bench.wakes == []
    # Why the transport's own idle clock is not used: it never gets far.
    assert bench.transport.client_idle_for_s() <= 5.0


def test_light_traffic_beside_the_delivery_check_counts_as_use():
    bench = _Bench()

    def traffic(tick):
        bench.transport._link_rx[PHONE.path_id] = bench.clock.t
        if tick % 1000 == 200:
            _delivery_check(bench)
        if tick % 40 == 0:  # 100 bytes every 200 ms, a quiet interactive session
            bench.client_data(100)

    bench.run(20.0, traffic)
    assert bench.wakes


def test_an_answer_that_arrives_after_its_round_was_counted_is_not_client_traffic():
    activity = ClientActivity(2624)
    activity.sample(0.0, 0, 0)
    activity.sample(1.0, 100_000, 1)
    assert activity.idle_for_s(1.0) == 0.0
    # The rest of that round lands after the baseline moved.
    activity.sample(1.5, 102_624, 1)
    assert activity.idle_for_s(1.5) == 0.5
    activity.sample(2.0, 102_625, 1)
    assert activity.idle_for_s(2.0) == 0.0


def test_a_silent_phone_gets_no_wake_packets():
    bench = _Bench()
    bench.in_use()

    def traffic(tick):
        if tick % 100 == 0:
            bench.client_data()

    bench.run(40.0, traffic)
    # Nothing has come back on the leg since it was attached at 0.
    assert 29.0 <= bench.wakes[-1][0] <= 30.0


def test_a_leg_that_is_not_a_link_any_more_gets_no_wake_packets():
    bench = _Bench()
    bench.in_use()
    bench.transport.remove_link(PHONE.path_id)
    bench.run(1.0)
    assert bench.wakes == []


def test_the_transport_reads_the_same_with_and_without_wake_packets():
    def readings(waker):
        bench = _Bench(waker=waker)

        def script(tick):
            if tick % 100 == 0:  # a probe every 500 ms, answered 40 ms later
                bench.transport.send_keepalives()
                bench.client_data()
            if tick % 100 == 8:
                bench.answer(PHONE)  # the other phone never answers
                bench.transport.run_once(0)

        bench.run(12.0, script)
        t = bench.transport
        facts = {
            leg.name: (
                t.link_rtt_ms(leg.path_id),
                t.link_loss_pct(leg.path_id),
                t.link_reply_id(leg.path_id),
                t.link_rx_age_s(leg.path_id),
                t.link_bytes()[leg.path_id],
            )
            for leg in (PHONE, OTHER)
        }
        return bench, facts, t.stats_dict()

    with_bench, with_facts, with_stats = readings(True)
    _bench, without_facts, without_stats = readings(False)
    assert len(with_bench.wakes) > 100, "nothing was sent, so nothing was compared"
    assert with_facts == without_facts
    assert with_stats == without_stats
    # And the readings are real ones: the script answers after 8 ticks of 5 ms.
    assert with_facts["phone-a"][0] == pytest.approx(40.0)
    assert with_facts["phone-a"][1] == 0.0
    assert with_facts["phone-b"][0] is None
    assert with_facts["phone-b"][1] == 100.0


def test_a_failed_send_is_said_once_retried_slowly_and_recovers(caplog):
    bench = _Bench()
    bench.in_use()
    bench.fail = True
    with caplog.at_level(logging.WARNING, logger="zippie.relay_wake"):
        bench.run(12.0)
    assert bench.wakes == []
    assert [r.getMessage() for r in caplog.records] == [
        "relay phone-a: cannot keep its wifi awake: [Errno 101] Network is unreachable"
    ]
    # One open per try, 5 s apart: the first at once, then two more in 12 s,
    # after the one that worked.
    assert len(bench.echo_socks) == 3
    assert all(sock.closed for sock in bench.echo_socks)
    bench.fail = False
    bench.run(6.0)
    assert bench.wakes


def test_a_pass_that_raises_is_logged_and_the_thread_goes_on(caplog, monkeypatch):
    monkeypatch.setattr(relay_wake, "RETRY_AFTER_S", 0.001)
    second_pass = threading.Event()
    calls = []

    class _Broken:
        def stats_dict(self):
            calls.append(1)
            if len(calls) > 1:
                second_pass.set()
            raise RuntimeError("boom")

    waker = RelayWaker(
        _Broken(), interval_s=0.05, idle_after_s=30.0, check_rounds=lambda: 0, check_round_bytes=1
    )
    thread = threading.Thread(target=waker.run, daemon=True)
    with caplog.at_level(logging.ERROR, logger="zippie.relay_wake"):
        thread.start()
        assert second_pass.wait(5.0)
        waker.stop()
        thread.join(5.0)
    assert not thread.is_alive()
    assert caplog.records[0].exc_info[1].args == ("boom",)


def test_the_real_socket_is_pinned_and_drops_every_answer(monkeypatch):
    made = []

    class _Raw:
        def __init__(self, *args):
            self.args, self.options, self.closed = args, [], False
            made.append(self)

        def setblocking(self, flag):
            self.blocking = flag

        def setsockopt(self, *option):
            if option[2] == b"gone0\0":
                raise OSError(19, "No such device")
            self.options.append(option)

        def close(self):
            self.closed = True

    monkeypatch.setattr(socket, "socket", _Raw)
    monkeypatch.setattr(socket, "SO_BINDTODEVICE", 25, raising=False)
    sock = relay_wake.open_echo_socket("br-lan")
    assert sock.args == (socket.AF_INET, socket.SOCK_RAW, socket.IPPROTO_ICMP)
    assert sock.blocking is False
    # linux/icmp.h: ICMP_FILTER is option 1 at level SOL_RAW (255), a set bit drops.
    assert sock.options == [
        (255, 1, b"\xff\xff\xff\xff"),
        (socket.SOL_SOCKET, 25, b"br-lan\0"),
    ]
    with pytest.raises(OSError):
        relay_wake.open_echo_socket("gone0")
    assert made[-1].closed, "a socket that could not be pinned was leaked"


# ---- policy ----------------------------------------------------------------


def _config(tmp_path, policy=None, paths=()):
    return parse_config(
        {
            "agent": {"state_dir": str(tmp_path), "run_dir": str(tmp_path / "run")},
            "home": {"endpoint": "home.example", "server_public_key": "server-key"},
            "policy": {"datapath": "packet", "mode": "aggregate", **(policy or {})},
            "paths": list(paths),
        }
    )


def test_defaults_and_config_loader(tmp_path):
    # 50 ms and 30 s are the ticket's figures.
    assert wake_settings(PolicyConfig()) == (0.05, 30.0)
    assert wake_settings(_config(tmp_path).policy) == (0.05, 30.0)
    loaded = _config(tmp_path, {"relay_wake_interval_ms": 80, "relay_wake_idle_after_s": 90})
    assert wake_settings(loaded.policy) == (0.08, 90.0)


@pytest.mark.parametrize(
    ("interval_ms", "idle_s", "expected"),
    [
        (1, 30.0, (0.02, 30.0)),
        (20, 30.0, (0.02, 30.0)),
        (60_000, 30.0, (1.0, 30.0)),
        (50, 0.5, (0.05, 10.0)),
        (50, 1e9, (0.05, 600.0)),
        (50, float("inf"), (0.05, 600.0)),
    ],
)
def test_out_of_range_settings_clamp(interval_ms, idle_s, expected):
    policy = PolicyConfig(relay_wake_interval_ms=interval_ms, relay_wake_idle_after_s=idle_s)
    assert wake_settings(policy) == expected


@pytest.mark.parametrize(
    ("interval_ms", "idle_s"), [(0, 30.0), (-5, 30.0), (50, 0.0), (50, -1.0), (50, float("nan"))]
)
def test_zero_in_either_field_is_off(tmp_path, monkeypatch, interval_ms, idle_s):
    policy = {"relay_wake_interval_ms": interval_ms, "relay_wake_idle_after_s": idle_s}
    bond = _started(tmp_path, monkeypatch, policy)
    assert bond._relay_waker is None


# ---- the agent -------------------------------------------------------------


class _Datapath:
    """The links the agent attaches, and nothing on the wire."""

    def __init__(self):
        self.links = {}

    def add_link(self, link):
        self.links[link.path_id] = link
        return True

    def remove_link(self, path_id):
        self.links.pop(path_id)

    def link_bytes(self):
        return {}

    def link_rx_age_s(self, _path_id):
        return 0.0

    def stats_dict(self):
        return {"client_payload_bytes": 0}

    def client_idle_for_s(self):
        return 0.0

    def set_link_weight(self, _path_id, _weight): ...
    def set_link_health(self, _path_id, _healthy): ...
    def forget_link(self, _path_id): ...
    def send_keepalives(self): ...
    def run(self): ...
    def close(self): ...


def _started(tmp_path, monkeypatch, policy=None, paths=()):
    monkeypatch.setattr("zippie.datapath_port.make_datapath", lambda *_a, **_k: _Datapath())
    bond = BondAgent(_config(tmp_path, policy, paths))
    bond._resolve_home_ip = lambda: "203.0.113.9"
    monkeypatch.setattr(bond, "_packet_prover", lambda *_a: None)
    for path in bond.paths:
        path.interface = path.config.match.interface
        path.state = PathState.UP
        path.effective_weight = 100
    bond.start_transport()
    return bond


def test_the_agent_offers_only_local_relay_legs(tmp_path, monkeypatch):
    paths = [
        {"name": "dish", "interface": "eth0"},
        {"name": "cable", "interface": "eth1"},
        {"name": "phone-a", "interface": "br-lan", "relay_endpoint": "192.0.2.21:51999"},
        {"name": "phone-shed", "interface": "br-lan", "relay_endpoint": "192.0.2.22:51999"},
        {"name": "far", "interface": "br-lan", "relay_endpoint": "203.0.113.50:51999"},
        # Falls back to dialing home, which is not a phone.
        {"name": "typo", "interface": "br-lan", "relay_endpoint": "192.0.2.23:port"},
        {
            "name": "standby",
            "interface": "br-lan",
            "relay_endpoint": "192.0.2.24:51999",
            "tier": 2,
        },
    ]
    # The local network is played by a documentation range, because this file is
    # public. test_dynamic_legs.py holds what is_private_v4 itself accepts.
    monkeypatch.setattr("zippie.agent.is_private_v4", lambda host: host.startswith("192.0.2."))
    bond = _started(tmp_path, monkeypatch, paths=paths)
    waker = bond._relay_waker
    next(p for p in bond.paths if p.name == "phone-shed").shed_for_latency = True
    bond.sync_transport()
    ids = bond._transport_ids
    assert waker._legs == (
        WakeLeg(ids["phone-a"], "phone-a", "192.0.2.21", "br-lan"),
        WakeLeg(ids["phone-shed"], "phone-shed", "192.0.2.22", "br-lan"),
    )

    # A phone that left is not woken after the next pass.
    bond.paths = [p for p in bond.paths if p.name != "phone-a"]
    bond.sync_transport()
    assert [leg.name for leg in waker._legs] == ["phone-shed"]

    bond.stop_transport()
    assert waker._stop.is_set()
    assert bond._relay_waker is None


def test_the_delivery_check_is_counted_before_its_pings_leave(tmp_path, monkeypatch):
    bond = BondAgent(_config(tmp_path))
    bond._transport = _Datapath()
    counted = []
    waits = iter([False, True])
    # The prover is bound to its stream's own stop Event now (#704), so the
    # bounded wait goes on that Event, and the pair arrives as arguments.
    stop, stream = bond._new_prover_binding()
    monkeypatch.setattr(stop, "wait", lambda _s: next(waits))
    monkeypatch.setattr("zippie.agent.Path.exists", lambda _self: True)

    def counting_ping(*_a, size=None, **_k):
        counted.append((bond._prover_rounds, size))
        return 40.0, 0.0

    monkeypatch.setattr("zippie.agent.net.ping_rtt_ms", counting_ping)
    bond._packet_prover(stop, stream)
    assert counted == [(1, None), (1, 1184)]


def test_one_delivery_check_round_costs_what_the_transport_counts_for_it():
    """WireGuard's format: a 16-byte header, the packet padded to 16, a 16-byte
    tag. An echo packet is its payload, 56 by default, plus 28 of headers."""
    transport = _Bench(waker=False).transport
    for echo_payload in (56, 1184):
        padded = -(-(echo_payload + 28) // 16) * 16
        transport.send_payload(struct.pack("<I", 4) + bytes(12 + padded + 16))
    one_way = transport.stats.client_payload_tx_bytes
    assert one_way == 1312
    assert PACKET_PROVE_ROUND_BYTES == 2 * one_way


def _reserve(tmp_path, monkeypatch, neighbor="original", interval=4):
    from zippie.dynamic import DynamicLegs

    monkeypatch.setattr("zippie.dynamic.is_private_v4", lambda host: host == PHONE.host)
    monkeypatch.setattr("zippie.dynamic.lan_neighbor", lambda host: neighbor)
    clock = _Clock()
    primary = {"name": "primary", "interface": "eth0"}
    bond = _started(tmp_path, monkeypatch, {"relay_standby_interval_s": interval}, [primary])
    bond.dynamic = DynamicLegs(clock)
    leg = bond.dynamic.announce(
        name=PHONE.name, host=PHONE.host, port=RELAY_PORT, tier=2, managed=True
    )
    bond.reconcile_dynamic_legs()
    path = bond._dynamic_paths[PHONE.name]
    path.interface = PHONE.device
    path.state = PathState.DEGRADED
    bond.sync_transport()
    return bond, clock, leg


def test_standby_failover(tmp_path, monkeypatch):
    bond, clock, leg = _reserve(tmp_path, monkeypatch)
    try:
        # The default 45 second lease passes while the preferred tier is up.
        clock.t += 44
        bond.dynamic.confirm_standby(leg, True, 4)
        clock.t += 3
        bond.reconcile_dynamic_legs()
        assert PHONE.name in bond._dynamic_paths
        assert bond._transport_ids[PHONE.name] not in bond._transport.links
        bond.paths[0].state = PathState.DOWN
        bond.sync_transport()
        assert bond._transport_ids[PHONE.name] in bond._transport.links
        assert bond._standby == ()
        # Fresh transport replies must take over before the standby grace ends.
        monkeypatch.setattr(bond._transport, "link_rx_age_s", lambda pid: 0.5, raising=False)
        clock.t += 3
        bond.sync_transport()
        clock.t += 3
        assert bond.dynamic.live() == [leg]
        monkeypatch.setattr(bond._transport, "link_rx_age_s", lambda pid: None)
        bond.sync_transport()
        clock.t += 5  # The last reply only covers two four-second periods.
        assert bond.dynamic.live() == []
    finally:
        bond.stop_transport()


@pytest.mark.parametrize(("neighbor", "loss"), [("original", 100), ("replacement", 0), (None, 0)])
def test_standby_expiry(tmp_path, monkeypatch, neighbor, loss):
    bond, clock, leg = _reserve(tmp_path, monkeypatch, neighbor)
    try:
        clock.t += 44
        monkeypatch.setattr("zippie.dynamic.lan_neighbor", lambda host: "original")
        monkeypatch.setattr("zippie.net.ping_rtt_ms", lambda *a, **kw: (None, loss))
        bond._probe_standby()
        clock.t += 1
        assert bond.dynamic.live() == []  # Original lease boundary on silence.
    finally:
        bond.stop_transport()


@pytest.mark.parametrize("move", [True, False])
def test_standby_race(tmp_path, monkeypatch, move):
    bond, clock, leg = _reserve(tmp_path, monkeypatch)
    try:
        clock.t += 44
        if move:
            bond.dynamic.announce(name=PHONE.name, host=PHONE.host, port=RELAY_PORT + 1, lease_s=5)
        else:
            bond.dynamic.withdraw(PHONE.name)
        bond.dynamic.confirm_standby(leg, True, 4)
        clock.t += 5  # Even the replacement lease has expired by now.
        assert bond.dynamic.live() == []
    finally:
        bond.stop_transport()


def test_standby_probe(tmp_path, monkeypatch):
    bond, clock, leg = _reserve(tmp_path, monkeypatch)
    calls = []

    def reply(host, **kwargs):
        calls.append((host, kwargs))
        return 900, 0

    monkeypatch.setattr("zippie.net.ping_rtt_ms", reply)
    try:
        assert bond.config.policy.relay_standby_interval_s == 4
        assert bond._standby == (leg,)
        # A minimum IPv4 echo on the local bridge, even with an idle bond.
        clock.t += 44
        bond._probe_standby()
        assert calls == [
            (PHONE.host, {"interface": PHONE.device, "count": 1, "timeout_s": 1, "size": 0})
        ]
        clock.t += 2
        assert bond.dynamic.live() == [leg]
        # The standby contract caps grace at fifteen minutes after announcement.
        for elapsed in range(48, 900, 2):
            clock.t = 100 + elapsed
            bond._probe_standby()
        clock.t = 1000
        assert bond.dynamic.live() == []
    finally:
        bond.stop_transport()


def test_standby_intermittent_loss(tmp_path, monkeypatch):
    bond, clock, leg = _reserve(tmp_path, monkeypatch, interval=3)
    start = clock.t
    try:
        # Field sample: 23 replies and one timeout. Replay across the 15 minute cap.
        losses = iter(([0] * 23 + [100]) * 13)
        monkeypatch.setattr("zippie.net.ping_rtt_ms", lambda *a, **kw: (None, next(losses)))
        for elapsed in range(3, 900, 3):
            clock.t = start + elapsed
            bond._probe_standby()
            assert bond.dynamic.live() == [leg]
        clock.t = start + 900
        assert bond.dynamic.live() == []
    finally:
        bond.stop_transport()


def test_standby_departure(tmp_path, monkeypatch):
    bond, clock, leg = _reserve(tmp_path, monkeypatch, interval=3)

    def timeout(*args, **kwargs):
        clock.t += kwargs["timeout_s"]
        return None, 100

    try:
        clock.t += 44
        bond.dynamic.confirm_standby(leg, True, 3)
        monkeypatch.setattr("zippie.net.ping_rtt_ms", timeout)
        # The loop waits three seconds between passes plus one second per timeout.
        for _ in range(4):
            clock.t += 3
            bond._probe_standby()
            assert bond.dynamic.live() == [leg]
        clock.t += 3
        bond._probe_standby()
        assert bond.dynamic.live() == []
    finally:
        bond.stop_transport()


def test_silent_promotion(tmp_path, monkeypatch):
    bond, clock, leg = _reserve(tmp_path, monkeypatch, interval=3)
    try:
        clock.t += 44
        bond.dynamic.confirm_standby(leg, True, 3)
        clock.t += 3
        bond.dynamic.confirm_standby(leg, False, 3)
        assert bond.dynamic.live() == [leg]
        bond.paths[0].state = PathState.DOWN
        monkeypatch.setattr(bond._transport, "link_rx_age_s", lambda pid: None, raising=False)
        monkeypatch.setattr(bond._transport, "link_rtt_ms", lambda pid: None, raising=False)
        bond.sync_transport()
        assert bond._transport_ids[leg.name] in bond._transport.links
        path = bond._dynamic_paths[leg.name]
        bond._probe_packet_leg(path)
        assert path.state is PathState.DOWN
        assert path.effective_weight == 0
        # A silent promotion gets at most the old two-period handoff window.
        clock.t += 6
        assert bond.dynamic.live() == []
    finally:
        bond.stop_transport()


def test_standby_renewals_do_not_trigger_managed_rejoin(tmp_path, monkeypatch):
    bond, clock, leg = _reserve(tmp_path, monkeypatch)
    try:
        # Two full leases with no transport replies while tier one carries.
        for _ in range(6):
            clock.t += 15
            bond.dynamic.announce(name=leg.name, host=leg.host, port=leg.port, tier=2, managed=True)
            bond.reconcile_dynamic_legs()
            bond.sync_transport()
            assert leg.name in bond._dynamic_paths
    finally:
        bond.stop_transport()


def test_standby_neighbor_table(monkeypatch):
    from zippie.dynamic import lan_neighbor

    # Only a complete entry on the local bridge can pin the announcing phone.
    rows = [f"{PHONE.host} 0x1 0x0 pending * {PHONE.device}", f"{PHONE.host} 0x1 0x2 other * eth0"]
    monkeypatch.setattr("zippie.dynamic.Path.read_text", lambda self: "\n".join(rows))
    assert lan_neighbor(PHONE.host) is None
    rows.append(f"{PHONE.host} 0x1 0x2 original * {PHONE.device}")
    assert lan_neighbor(PHONE.host) == "original"


def test_standby_reassignment_before_next_echo(tmp_path, monkeypatch):
    bond, clock, leg = _reserve(tmp_path, monkeypatch)
    try:
        clock.t += 44
        bond.dynamic.confirm_standby(leg, True, 4)
        clock.t += 2
        # A replacement neighbor takes over between the last echo and failover.
        monkeypatch.setattr("zippie.dynamic.lan_neighbor", lambda host: "replacement")
        bond.reconcile_dynamic_legs()
        assert leg.name not in bond._dynamic_paths
    finally:
        bond.stop_transport()


def test_standby_disabled(tmp_path, monkeypatch):
    bond, clock, leg = _reserve(tmp_path, monkeypatch, interval=0)
    try:
        assert bond._standby == ()  # Zero disables the independent reserve policy.
        clock.t += 45
        assert bond.dynamic.live() == []
    finally:
        bond.stop_transport()
