"""Two real Go engines and two real home ends run beside each other on the same ports
(#803). Each engine hears only the home end of its own colour, and when the newcomers
are killed the first pair has everything again."""

from __future__ import annotations

import errno
import socket
import struct
import subprocess
import sys
import threading
import time

import pytest
from go_engine import free_port, go_binary  # noqa: F401
from test_datapath_contract import wait_for

from zippie import transport
from zippie.auth import AuthLevel
from zippie.datapath import Frame
from zippie.go_datapath import _Control
from zippie.home_transport import HomeTransportConfig, build_home_transport

pytestmark = pytest.mark.skipif(sys.platform != "linux", reason="needs Linux port sharing")


class _WireGuards:
    """The tunnel's two ends. The far one answers whoever delivered a packet, which is
    what WireGuard's roaming comes to."""

    def __init__(self) -> None:
        self.near, self.far = (self._socket() for _ in range(2))
        self.by_home: dict[int, set[int]] = {}
        self.back: dict[int, float] = {}
        self._go = True
        self._threads = [threading.Thread(target=f, daemon=True) for f in (self._far, self._near)]
        for thread in self._threads:
            thread.start()

    @staticmethod
    def _socket() -> socket.socket:
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 1 << 22)
        sock.bind(("127.0.0.1", 0))
        sock.settimeout(0.1)
        return sock

    def _far(self) -> None:
        while self._go:
            try:
                data, source = self.far.recvfrom(2048)
            except socket.timeout:
                continue
            self.by_home.setdefault(source[1], set()).add(struct.unpack_from("!I", data)[0])
            self.far.sendto(data, source)

    def _near(self) -> None:
        while self._go:
            try:
                data = self.near.recv(2048)
            except socket.timeout:
                continue
            self.back[struct.unpack_from("!I", data)[0]] = time.monotonic()

    def send(self, port: int, first: int, count: int, at_half=None) -> None:
        for i in range(count):
            if at_half and i == count // 2:
                at_half()
            self.near.sendto(struct.pack("!I", first + i) + bytes(396), ("127.0.0.1", port))
            time.sleep(0.0005)
        time.sleep(0.4)

    def close(self) -> None:
        self._go = False
        for thread in self._threads:
            thread.join(timeout=2)
        self.near.close()
        self.far.close()


def home_auth(key) -> dict:
    return {"auth_level": AuthLevel.REQUIRE, "auth_key_file": str(key)} if key else {}


class _Pair:
    """One router engine, as a process, and one home end."""

    def __init__(
        self, binary, folder, tunnel, router_port, home_port, join=None, legs=None, key=None
    ):
        self.local, self.key = free_port(), key
        self.home = build_home_transport(
            HomeTransportConfig(
                listen_addr=("127.0.0.1", home_port),
                local_addr=("127.0.0.1", self.local),
                wg_server=tunnel.far.getsockname(),
                join=join,
                **home_auth(key),
            )
        )
        self._thread = threading.Thread(target=self.home.run, daemon=True)
        self._thread.start()
        path = folder / f"{join or 'first'}.sock"
        command = [str(binary), "-role=travel", f"-local-port={router_port}"]
        command += [f"-control-socket={path}", "-stats-interval=0"]
        if key:
            command += ["-auth=require", f"-auth-key-file={key}", "-auth-peer-id=1"]
        self.engine = subprocess.Popen(
            [*command, f"-join={join}"] if join else command, stderr=subprocess.DEVNULL
        )
        self.control = _Control(path, 2.0)
        wait_for("the engine", path.exists)
        leg = {"device": "", "remote": f"127.0.0.1:{home_port}", "weight": 100, "healthy": True}
        legs = legs or [{**leg, "path_id": i, "name": f"leg{i}"} for i in (1, 2)]
        assert "failed" not in self.control.call("sync_links", links=legs)
        # Until the filters are on, some microseconds, the kernel may hand over a frame
        # of the other colour. It is refused, and not counted here.
        time.sleep(0.05)
        self._at_start = self._refused()
        self.control.call("keepalives")

    def _refused(self) -> tuple[int, int]:
        stats = self.control.call("stats")["stats"]["transport"]
        return stats["unauthenticated"], self.home.stats.unauthenticated

    def strangers(self) -> tuple[int, int]:
        """Frames of the other colour the router's engine and the home end were handed."""
        now = self._refused()
        return now[0] - self._at_start[0], now[1] - self._at_start[1]

    def kill(self) -> None:
        self.engine.kill()
        self.engine.wait()

    def close(self) -> None:
        self.control.close()
        self.kill()
        self.home.stop()
        self._thread.join(timeout=5)
        self.home.close()


@pytest.fixture()
def two(go_binary, tmp_path_factory):  # noqa: F811
    folder = tmp_path_factory.mktemp("s")
    tunnel = _WireGuards()
    ports = free_port(), free_port()
    pairs = [_Pair(go_binary, folder, tunnel, *ports)]
    try:
        legs = pairs[0].control.call("links")["links"]
        pairs.append(_Pair(go_binary, folder, tunnel, *ports, join="odd", legs=legs))
        yield tunnel, ports[0], pairs
    finally:
        for pair in pairs:
            pair.close()
        tunnel.close()


def test_each_engine_hears_only_the_home_end_of_its_colour(two):
    tunnel, port, (old, new) = two
    first = 0
    # The ticket's bound is two points; one standard deviation of 3000 draws is 0.55.
    for share, low, high in ((0, 0, 0), (10, 240, 360), (100, 2990, 3000)):
        new.control.call("share", percent=share)
        tunnel.send(port, first, 3000)
        ours = range(first, first + 3000)
        by = [len(tunnel.by_home.get(p.local, set()).intersection(ours)) for p in (old, new)]
        assert low <= by[1] <= high, (share, by)
        assert sum(by) >= 2990, (share, by)
        assert len(set(tunnel.back).intersection(ours)) >= 2990, share
        first += 3000
    assert old.strangers() == new.strangers() == (0, 0)


def test_killing_the_newcomer_costs_less_than_a_tenth_of_a_second(two):
    tunnel, port, (old, new) = two
    new.control.call("share", percent=100)
    tunnel.send(port, 0, 3000, at_half=new.kill)
    when = [tunnel.back[i] for i in sorted(tunnel.back)]
    pauses = [when[i + 1] - when[i] for i in range(len(when) - 1)]
    # The ticket's bound.
    assert max(pauses) < 0.1
    assert len(tunnel.by_home[old.local]) >= 1400


def test_a_kernel_without_the_filter_refuses_the_second_home_end(monkeypatch):
    port = free_port()
    config = HomeTransportConfig(listen_addr=("127.0.0.1", port), local_addr=("127.0.0.1", 0))
    first = build_home_transport(config)

    class NoFilter(socket.socket):
        def setsockopt(self, level, option, *value):
            if option == 51:  # SO_ATTACH_REUSEPORT_CBPF, asm-generic/socket.h
                raise OSError(errno.ENOPROTOOPT, "Protocol not available")
            super().setsockopt(level, option, *value)

    try:
        monkeypatch.setattr(transport.socket, "socket", NoFilter)
        config.join = "odd"
        with pytest.raises(transport.TransportError, match=str(port)):
            build_home_transport(config)
    finally:
        first.close()


def test_a_joiner_has_the_colour_it_was_given(monkeypatch):
    monkeypatch.setattr(transport.os, "urandom", lambda n: bytes.fromhex("00000007"))
    # By hand: 7 is 0b111. Even clears the last bit, odd keeps it.
    assert (transport.new_epoch("even"), transport.new_epoch("odd")) == (6, 7)


def test_a_home_end_that_joined_never_follows_the_other_colour():
    """Between its bind and its filter it can be handed a frame of the other version. It
    believes the first epoch it hears, so that one would make it refuse its own router."""
    port = free_port()
    config = HomeTransportConfig(listen_addr=("127.0.0.1", port), local_addr=("127.0.0.1", 0))
    first = build_home_transport(config)
    config.join = "odd"
    joiner = build_home_transport(config)
    try:
        taken = [
            joiner._pass_epoch_gate(Frame(seq=1, path_id=1, payload=b"x", epoch=e))
            for e in (8, 9, 8, 9)
        ]
        assert taken == [False, True, False, True]
        assert first._pass_epoch_gate(Frame(seq=1, path_id=1, payload=b"x", epoch=9))
    finally:
        joiner.close()
        first.close()
