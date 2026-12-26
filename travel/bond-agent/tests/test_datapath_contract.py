"""One set of cases, run against both adapters behind DatapathPort (#733).

The agent must not be able to tell which engine it drives. Each case talks to a
far end written here, a UDP socket that answers probes the way the home end does
(transport.py `_answer_control`), so neither engine is judged by the other.

Expected values: a probe is a bare 17-byte v2 header, and the metered bytes add
the 28 bytes of IPv4 and UDP header (`_IPV4_UDP_HEADER_BYTES`).
"""

from __future__ import annotations

import socket
import threading
import time

import pytest
from go_engine import free_port, go_binary, socket_path  # noqa: F401

from zippie.datapath import FLAG_KEEPALIVE, FLAG_KEEPALIVE_REPLY, Frame
from zippie.datapath_port import DatapathPort, LinkEndpoint, make_datapath
from zippie.go_datapath import GoEngine

HEADER = 17
OVERHEAD = 28


def wait_for(what, check, timeout=10.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if check():
            return
        time.sleep(0.02)
    raise AssertionError(f"never happened: {what}")


class FarEnd:
    """The home side of one leg. Answers probes while `answering` is set."""

    def __init__(self) -> None:
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.sock.bind(("127.0.0.1", 0))
        self.sock.settimeout(0.1)
        self.answering = True
        self.payloads: list[bytes] = []
        self.probes = 0
        self.peer = None
        self._open = True
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()

    @property
    def address(self):
        return self.sock.getsockname()

    def _serve(self) -> None:
        while self._open:
            try:
                raw, self.peer = self.sock.recvfrom(65535)
            except socket.timeout:
                continue
            frame = Frame.unpack(raw)
            if not frame.flags & FLAG_KEEPALIVE:
                self.payloads.append(frame.payload)
                continue
            self.probes += 1
            if self.answering:
                self.send(frame.seq, b"", FLAG_KEEPALIVE | FLAG_KEEPALIVE_REPLY, frame.path_id)

    def send(self, seq, payload, flags=0, path_id=1) -> None:
        frame = Frame(seq=seq, path_id=path_id, payload=payload, flags=flags, epoch=77)
        self.sock.sendto(frame.pack(), self.peer)

    def close(self) -> None:
        self._open = False
        self._thread.join()
        self.sock.close()


@pytest.fixture(params=["python", "go"])
def bond(request, socket_path):  # noqa: F811
    port = free_port()
    engine = None
    if request.param == "go":
        binary = request.getfixturevalue("go_binary")
        engine = GoEngine(socket_path=socket_path, binary=binary, poll_s=0.1)
    datapath = make_datapath(request.param, ("127.0.0.1", port), go_engine=engine)
    datapath.port = port
    thread = threading.Thread(target=datapath.run, daemon=True)
    thread.start()
    yield datapath
    ended_on = datapath.engine
    datapath.close()
    thread.join(timeout=5)
    assert not thread.is_alive()
    assert ended_on == request.param, "the engine changed under the test"


@pytest.fixture()
def far():
    end = FarEnd()
    yield end
    end.close()


@pytest.fixture()
def other():
    end = FarEnd()
    yield end
    end.close()


def attach(bond, end, path_id=1, **fields):
    link = LinkEndpoint(path_id, f"leg{path_id}", None, end.address, **fields)
    wait_for("the leg to attach", lambda: bond.add_link(link))


def wireguard(bond):
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.settimeout(5)
    sock.connect(("127.0.0.1", bond.port))
    return sock


def data(size=600, tag=0):
    """A WireGuard data packet, too big to be duplicated by default."""
    return b"\x04\0\0\0" + bytes([tag]) * (size - 4)


def test_both_adapters_satisfy_the_port(bond):
    assert isinstance(bond, DatapathPort)


def test_an_answered_probe_gives_every_link_fact(bond, far):
    attach(bond, far)
    assert bond.link_rtt_ms(1) is None
    assert bond.link_reply_id(1) is None
    assert bond.link_loss_pct(1) is None
    assert bond.link_loss_resolution_pct(1) is None
    assert bond.link_rx_age_s(1) < 5

    bond.send_keepalives()

    wait_for("a round trip", lambda: bond.link_rtt_ms(1) is not None)
    assert 0 <= bond.link_rtt_ms(1) < 1000
    first = bond.link_reply_id(1)
    assert bond.link_loss_pct(1) == 0
    assert bond.link_loss_resolution_pct(1) == 100
    assert bond.link_bytes() == {1: (HEADER + OVERHEAD, HEADER + OVERHEAD)}

    bond.send_keepalives()
    wait_for("a new reply id", lambda: bond.link_reply_id(1) != first)
    assert bond.link_loss_resolution_pct(1) == 50


def test_an_unanswered_leg_ages_and_reads_as_lost(bond, far):
    far.answering = False
    attach(bond, far)
    # Eight probes may be outstanding, so the ninth makes the first one lost.
    for _ in range(9):
        bond.send_keepalives()
    wait_for("loss", lambda: bond.link_loss_pct(1) == 100)
    age = bond.link_rx_age_s(1)
    time.sleep(0.3)
    assert bond.link_rx_age_s(1) >= age + 0.25
    assert bond.link_rtt_ms(1) is None


def test_an_unknown_leg_is_unknown_and_not_zero(bond):
    assert bond.link_rtt_ms(9) is None
    assert bond.link_reply_id(9) is None
    assert bond.link_rx_age_s(9) is None
    assert bond.link_loss_pct(9) is None
    assert bond.link_loss_resolution_pct(9) is None
    assert bond.link_bytes() == {}
    # The agent may ask for any of these before the leg exists.
    bond.set_link_weight(9, 5)
    bond.set_link_health(9, True)
    bond.remove_link(9)
    bond.forget_link(9)


def test_a_removed_leg_keeps_its_bytes_and_loss_until_it_is_forgotten(bond, far):
    attach(bond, far)
    bond.send_keepalives()
    wait_for("a round trip", lambda: bond.link_rtt_ms(1) is not None)

    bond.remove_link(1)

    assert bond.link_bytes() == {1: (HEADER + OVERHEAD, HEADER + OVERHEAD)}
    assert bond.link_loss_pct(1) == 0
    assert bond.link_rtt_ms(1) is None
    assert bond.link_rx_age_s(1) is None
    probes = far.probes
    bond.send_keepalives()
    time.sleep(0.2)
    assert far.probes == probes, "a removed leg was probed"

    bond.forget_link(1)
    assert bond.link_bytes() == {}
    assert bond.link_loss_pct(1) is None


def test_a_leg_that_cannot_open_is_refused_and_the_others_carry_on(bond, far, other):
    attach(bond, far)
    missing = LinkEndpoint(2, "gone", "nosuchdev0", other.address)
    assert bond.add_link(missing) is False
    bond.send_keepalives()
    wait_for("the good leg to answer", lambda: bond.link_rtt_ms(1) is not None)
    assert bond.stats_dict()["links"] == 1


def test_a_held_leg_is_probed_and_carries_nothing(bond, far, other):
    attach(bond, far, 1)
    attach(bond, other, 2)
    bond.set_link_weight(2, 0)
    bond.set_link_health(2, False)
    bond.send_keepalives()
    wait_for("both legs to answer", lambda: bond.link_rtt_ms(1) and bond.link_rtt_ms(2))
    with wireguard(bond) as wg:
        for tag in range(20):
            wg.send(data(tag=tag))
        wait_for("twenty packets on the carrying leg", lambda: len(far.payloads) == 20)
    assert other.payloads == []

    bond.set_link_weight(2, 100)
    bond.set_link_health(2, True)
    bond.set_link_weight(1, 0)
    bond.set_link_health(1, False)
    with wireguard(bond) as wg:
        wg.send(data(tag=99))
        wait_for("the released leg to carry", lambda: other.payloads == [data(tag=99)])


def test_delivery_and_client_traffic_are_counted(bond, far):
    attach(bond, far)
    with wireguard(bond) as wg:
        wg.send(data(132))
        wait_for("the packet at the far end", lambda: far.payloads == [data(132)])
        far.send(0, data(232, tag=7))
        assert wg.recv(2048) == data(232, tag=7)
    wait_for("the delivery", lambda: bond.reassembler.stats.delivered == 1)
    assert bond.reassembler.stats.delivered_bytes == 232
    # A data packet carries its length minus 32 of client bytes: 100 and 200.
    wait_for("the client bytes", lambda: bond.stats_dict()["client_payload_bytes"] == 300)
    assert bond.client_idle_for_s() < 5
    time.sleep(0.4)
    assert bond.client_idle_for_s() >= 0.3


def test_the_stats_document_has_the_python_shape(bond, far):
    from zippie.transport import Transport

    attach(bond, far)
    reference = Transport(("127.0.0.1", 0))
    want, got = reference.stats_dict(), bond.stats_dict()
    reference.close()
    assert set(want) == set(got)
    for section, value in want.items():
        if isinstance(value, dict):
            assert set(value) <= set(got[section]), section
        else:
            assert isinstance(got[section], (int, float)), section
    assert (got["links"], got["healthy"]) == (1, 1)


def test_close_gives_the_port_back(bond, far):
    attach(bond, far)
    bond.close()
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.bind(("127.0.0.1", bond.port))
