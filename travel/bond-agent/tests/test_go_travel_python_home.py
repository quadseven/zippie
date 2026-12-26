"""A Go travel end against the Python home end that runs in production (#733).

The whole path, with the real program on one side and the real home transport on
the other: WireGuard's socket, the engine, two bad legs, home, and back. The
legs lose 3% of datagrams each way, jitter by up to 5 ms, and one is 60 ms slower
than the other, so frames arrive far out of order.

The numbers asserted are the ones the design states: NACK recovery hides loss
(D5), and the reorder deadline covers the skew (#62), as
(skew + 20 ms) / 0.6 in transport.py.
"""

from __future__ import annotations

import collections
import contextlib
import heapq
import random
import selectors
import socket
import struct
import sys
import threading
import time

import pytest
from go_engine import free_port, go_binary, socket_path  # noqa: F401
from test_datapath_contract import wait_for

from zippie.auth import AuthLevel, build_identity, parse_auth_level
from zippie.datapath_port import LinkEndpoint, make_datapath
from zippie.go_datapath import GoEngine
from zippie.home_transport import HomeTransportConfig, build_home_transport

LOSS = 0.03
JITTER_S = 0.005
SKEW_S = 0.060
PACKETS = 1200
SEED = 733


class Road:
    """Two legs between travel and home that lose, delay and reorder.

    One thread and one clock. Each leg has its own socket towards home, so home
    sees two sources, as it does for two uplinks.
    """

    def __init__(self, home, delays_s):
        self._rng = random.Random(SEED)
        self._sel = selectors.DefaultSelector()
        self._due = []
        self._count = 0
        self._open = True
        self.dropped = 0
        self.legs = []
        self.muted = set()  # legs that carry nothing, by number
        self.loss = LOSS
        self.used = collections.defaultdict(list)  # sizes offered to each leg
        self._socks = []
        for number, delay in enumerate(delays_s):
            front, back = self._udp(), self._udp()
            travel = [None]
            self._sel.register(
                front, selectors.EVENT_READ, (front, back, travel, home, delay, number)
            )
            self._sel.register(
                back, selectors.EVENT_READ, (back, front, None, travel, delay, number)
            )
            self.legs.append(front.getsockname())
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def _udp(self):
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.bind(("127.0.0.1", 0))
        sock.setblocking(False)
        self._socks.append(sock)
        return sock

    def _run(self):
        while self._open:
            now = time.monotonic()
            while self._due and self._due[0][0] <= now:
                _, _, out, raw, to = heapq.heappop(self._due)
                out.sendto(raw, to)
            wait = self._due[0][0] - now if self._due else 0.05
            for key, _ in self._sel.select(max(0.0, min(wait, 0.05))):
                source, out, learn, to, delay, number = key.data
                raw, peer = source.recvfrom(65535)
                if learn is not None:
                    learn[0] = peer
                target = to[0] if isinstance(to, list) else to
                self.used[number].append(len(raw))
                if number in self.muted:
                    continue
                if self._rng.random() < self.loss:
                    self.dropped += 1
                    continue
                self._count += 1
                due = time.monotonic() + delay + self._rng.random() * JITTER_S
                heapq.heappush(self._due, (due, self._count, out, raw, target))

    def close(self):
        self._open = False
        self._thread.join()
        self._sel.close()
        for sock in self._socks:
            sock.close()


class Bond:
    def __init__(self, travel, home, road, client, server):
        self.travel, self.home, self.road = travel, home, road
        self.client, self.server = client, server

    def exchange(self, sender, receiver, to=None):
        """Send PACKETS numbered packets, 2 ms apart; return the numbers that
        arrive, in the order they do.

        One gap holds everything behind it for up to the reorder deadline, about
        0.25 s, and then releases it at once. At 2 ms that is some 125 packets,
        which the receiver's socket can hold. At 1 ms it could not, and the test
        blamed the engine for what its own socket dropped.
        """
        got = []
        done = threading.Event()

        def receive():
            while not done.is_set() and len(got) < PACKETS:
                try:
                    raw = receiver.recv(65535)
                except socket.timeout:
                    continue
                kind, number = struct.unpack("<II", raw[:8])
                if kind == 4 and len(raw) == 1000:
                    got.append(number)

        thread = threading.Thread(target=receive, daemon=True)
        thread.start()
        for number in range(PACKETS):
            packet = struct.pack("<II", 4, number) + b"\0" * 992
            if to is None:
                sender.send(packet)
            else:
                sender.sendto(packet, to)
            time.sleep(0.002)
        thread.join(timeout=5)
        done.set()
        thread.join()
        return got


@pytest.fixture(params=["off", "observe", "sign", "require"])
def bond(request, go_binary, socket_path, tmp_path):  # noqa: F811
    level = parse_auth_level(request.param)
    key_file = ""
    if level is not AuthLevel.OFF:
        path = tmp_path / "bond.key"
        path.write_text("k" * 44, encoding="ascii")
        path.chmod(0o600)
        key_file = str(path)

    server = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    server.bind(("127.0.0.1", 0))
    server.settimeout(0.2)
    home_port = free_port()
    home = build_home_transport(
        HomeTransportConfig(
            listen_addr=("127.0.0.1", home_port),
            local_addr=("127.0.0.1", free_port()),
            wg_server=server.getsockname(),
            overtake_max_bytes=250,
            first_max_kbps=2000,
            auth_level=level,
            auth_key_file=key_file,
        )
    )
    road = Road(("127.0.0.1", home_port), [0.0, SKEW_S])
    local = free_port()
    travel = make_datapath(
        "go",
        ("127.0.0.1", local),
        # Under what the skew needs, so that the deadline has to move.
        reorder_deadline_ms=100,
        overtake_max_bytes=250,
        first_max_kbps=2000,
        auth_level=level,
        identity=build_identity(level, key_file, 1),
        go_engine=GoEngine(
            socket_path=socket_path,
            binary=go_binary,
            auth_key_file=key_file,
            takeover_after_ms=500,
        ),
    )
    threads = [threading.Thread(target=end.run, daemon=True) for end in (home, travel)]
    for thread in threads:
        thread.start()
    client = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    client.connect(("127.0.0.1", local))
    client.settimeout(0.2)
    for sink in (client, server):
        sink.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 1 << 21)
    for path_id, remote in enumerate(road.legs):
        link = LinkEndpoint(path_id, f"leg{path_id}", None, remote)
        wait_for("the leg to attach", lambda link=link: travel.add_link(link))

    yield Bond(travel, home, road, client, server)

    assert travel.engine == "go"
    travel.close()
    home.stop()
    for thread in threads:
        thread.join(timeout=5)
    home.close()
    road.close()
    client.close()
    server.close()


def assert_hidden(name, got):
    """What the bond promises of one direction: whole, once and in order."""
    assert len(got) == len(set(got)), f"{name}: a packet was delivered twice"
    late = [(i, got[i - 1], n) for i, n in enumerate(got) if i and n < got[i - 1]]
    assert not late, f"{name}: out of order at (index, before, packet) {late}"
    # Both legs lose 3%. A resend can be lost too, and the first packets of a
    # stream have nothing before them to show a gap, so a few stay lost.
    assert len(got) >= 0.99 * PACKETS, f"{name}: {PACKETS - len(got)} packets lost"


def assert_recovered(end):
    """This end asked for what it missed, got some of it, and answered the other."""
    assert end["nacks"]["nacks_sent"] > 0
    assert end["nacks"]["recovery_count"] > 0
    assert end["retransmit"]["resent"] > 0
    assert end["transport"]["malformed"] == 0


def assert_authenticated(end, level):
    signed = level in (AuthLevel.SIGN, AuthLevel.REQUIRE)
    assert end["auth"]["level"] == str(level)
    assert (end["auth"]["verified"] > PACKETS) is signed
    assert (end["auth"]["legacy"] > PACKETS) is not signed
    assert end["auth"]["rejected"] == 0


def test_loss_and_skew_are_hidden_in_both_directions(bond, request):
    level = parse_auth_level(request.node.callspec.params["bond"])
    travel = bond.travel

    # The agent's part: probe until home has reported the skew and the deadline
    # has followed it. (110 + 20) / 0.6 = 216.7 for the smallest skew accepted
    # below. The round trip alone, about 125 ms, stops widening at 200.
    def probed():
        travel.send_keepalives()
        time.sleep(0.05)
        return travel.stats_dict()["recovery"]["reorder_deadline_ms"] >= 217

    wait_for("the reorder deadline to follow the skew", probed, timeout=20)
    fast, slow = travel.link_rtt_ms(0), travel.link_rtt_ms(1)
    # 60 ms each way, less the jitter one probe may see on the fast leg.
    assert slow - fast >= 2 * SKEW_S * 1000 - 2 * JITTER_S * 1000

    up = bond.exchange(bond.client, bond.server)
    down = bond.exchange(bond.server, bond.client, to=bond.home._local.getsockname())

    assert bond.road.dropped > 0.01 * 2 * PACKETS, "the road lost too little to test anything"
    assert_hidden("up", up)
    assert_hidden("down", down)

    ends = travel.stats_dict(), bond.home.stats_dict()
    for end in ends:
        assert_recovered(end)
    if level is AuthLevel.OFF:
        assert "auth" not in ends[0]
        return
    assert ends[0]["auth"]["key"] == ends[1]["auth"]["key"]
    for end in ends:
        assert_authenticated(end, level)


@pytest.mark.parametrize("bond", ["off"], indirect=True)
def test_home_shares_the_download_by_the_round_trip_go_reports(bond):
    """Home weighs a path by 5000 / the round trip its probes carry, with a floor
    of 50 ms (transport.py `_answer_control`): 100 for the fast leg and at most
    45 for one that takes 110 ms or more."""
    travel = bond.travel
    weights = bond.home.scheduler._paths

    def weighed():
        travel.send_keepalives()
        time.sleep(0.05)
        return len(weights) == 2 and (weights[0].weight == 100 and weights[1].weight <= 45)

    wait_for("home to prefer the fast leg", weighed)


def _call(bond, seconds, during=lambda elapsed: None):
    """A packet each 10 ms that the far side sends back: number -> (sent, answered)."""
    done = threading.Event()
    sent, answered = {}, {}
    home = bond.home._local.getsockname()

    def far_side():
        while not done.is_set():
            try:
                bond.server.sendto(bond.server.recv(65535), home)
            except socket.timeout:
                continue

    def near_side():
        while not done.is_set():
            try:
                number = struct.unpack("<II", bond.client.recv(65535)[:8])[1]
            except socket.timeout:
                continue
            answered.setdefault(number, time.monotonic())

    threads = [threading.Thread(target=side, daemon=True) for side in (far_side, near_side)]
    for thread in threads:
        thread.start()
    start = time.monotonic()
    while (elapsed := time.monotonic() - start) < seconds:
        during(elapsed)
        sent[len(sent)] = time.monotonic()
        bond.client.send(struct.pack("<II", 4, len(sent) - 1) + b"\0" * 192)
        time.sleep(0.01)
    time.sleep(0.5)
    done.set()
    for thread in threads:
        thread.join()
    return start, sent, answered


@pytest.mark.parametrize("bond", ["off", "require"], indirect=True)
def test_a_reserve_carries_a_call_within_a_second_and_is_silent_otherwise(bond):
    """The only carrying leg falls silent for four seconds in a call. The bound is the
    one the operator's calls need; the agent alone would take six seconds."""
    travel, road = bond.travel, bond.road
    travel.remove_link(1)
    travel.set_reserves([LinkEndpoint(1, "leg1", None, road.legs[1], weight=0)])
    time.sleep(1)  # home hears that the leg rests now
    travel.send_keepalives()
    road.used.clear()
    _call(bond, 1)
    # One byte wakes the reserve's radio when the far side pauses for 375 ms, and a busy
    # test machine can. It is no frame, so home does not learn the leg from it.
    assert set(road.used[1]) <= {1}, "a reserve nobody needs costs data"

    def gap(elapsed):
        road.muted = {0} if 1 <= elapsed < 5 else set()

    start, sent, answered = _call(bond, 9, gap)
    after = [number for number, at in sent.items() if 2 <= at - start < 5]
    held = [number for number in after if number in answered]
    # Both ways over a leg that loses 3%: at least 0.97 * 0.97 before any repair.
    assert len(held) >= 0.94 * len(after), f"{len(after) - len(held)} of {len(after)} lost"
    assert travel.stats_dict()["transport"]["takeovers"] == 1

    back = [number for number, at in sent.items() if at - start >= 7]
    assert sum(number in answered for number in back) >= 0.94 * len(back)
    road.used.clear()
    _call(bond, 2)
    assert set(road.used[1]) <= {1}, "the reserve still carries after the leg came back"


@pytest.mark.parametrize("bond", ["off"], indirect=True)
def test_a_call_goes_on_when_the_quicker_of_two_legs_falls_silent(bond):
    """Home sends a small packet once, on the quicker leg. The bound is a second, the
    same as for a reserve that takes over."""
    # One lost probe among the first few would send home to the slow leg by itself.
    bond.road.loss = 0
    for _ in range(3):
        bond.travel.send_keepalives()
        time.sleep(0.2)
    quickest = []

    def gap(elapsed):
        if elapsed >= 5 and not bond.road.muted:
            quickest.append(bond.home.scheduler.quickest)
            bond.road.muted = {0}

    _start, _sent, answered = _call(bond, 9, gap)
    assert quickest == [0], "the leg that falls silent has to be the one in use"
    arrived = sorted(answered.values())
    pause = max(arrived[i] - arrived[i - 1] for i in range(1, len(arrived)))
    assert pause < 1, f"nothing came back for {pause:.2f} s"


@pytest.mark.skipif(sys.platform != "linux", reason="reads the TOS byte as Linux gives it")
@pytest.mark.parametrize("bond", ["off", "require"], indirect=True)
def test_a_marked_packet_passes_a_download_in_both_directions(bond):
    """150 large packets go in at once, which is what home's socket surely holds on a
    test machine, then five marked ones of the same size, so that loss cannot take all."""
    travel, home = bond.travel, bond.home
    assert travel.engine == "go"
    _call(bond, 1)  # both ends have settled where the stream starts

    def overtaken(sender, to, receiver) -> int:
        """How many packets of the burst arrive before the first marked one."""
        for _ in range(150):
            sender.sendto(b"\4" + b"o" * 1199, to)
        sender.setsockopt(socket.IPPROTO_IP, socket.IP_TOS, 0x01)
        for _ in range(5):
            sender.sendto(b"\4" + b"m" * 1199, to)
        sender.setsockopt(socket.IPPROTO_IP, socket.IP_TOS, 0)
        before = 0
        while receiver.recv(65535)[1:2] != b"m":
            before += 1
        time.sleep(1)
        with contextlib.suppress(socket.timeout):
            while True:
                receiver.recv(65535)
        return before

    overtaken(bond.client, bond.client.getpeername(), bond.server)
    assert travel.stats_dict()["transport"]["sent_first"] == 5
    before = overtaken(bond.server, home._local.getsockname(), bond.client)
    assert home.stats.as_dict()["sent_first"] == 5, "home's stats line is made of this"
    # Home's loop is the slow part, so the marked ones pass most of the download there.
    assert before < 75, f"{before} of 150 packets of a download came first"
