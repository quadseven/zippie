"""A packet the bond's own sockets lose moves a counter (#750)."""

from __future__ import annotations

import errno
import socket
import sys

import pytest

from zippie.transport import LinkEndpoint, Transport

LOOP = ("127.0.0.1", 0)
# More than the largest buffer the bond asks for can hold (about 1800 frames).
BURST = 4000


@pytest.fixture
def transport():
    t = Transport(LOOP)
    t.add_link(LinkEndpoint(1, "leg", None, ("127.0.0.1", 9), listen=LOOP))
    yield t
    t.close()


def _overflow(sock: socket.socket) -> int:
    """Fill a socket nobody reads, then count what is missing from it."""
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sender:
        for _ in range(BURST):
            sender.sendto(b"x" * 1400, sock.getsockname())
    held = 0
    try:
        while sock.recv(2000):
            held += 1
    except BlockingIOError:
        pass
    return BURST - held


def _counters(t: Transport) -> dict:
    return t.stats_dict()["transport"]


@pytest.mark.skipif(sys.platform != "linux", reason="Linux keeps the count")
def test_receive_drops_are_counted_per_side_and_outlive_the_leg(transport):
    assert _counters(transport)["leg_receive_drops"] == 0
    lost = _overflow(transport._socks[1])
    assert lost > 0
    assert _counters(transport)["leg_receive_drops"] == lost
    assert _counters(transport)["local_receive_drops"] == 0

    local_lost = _overflow(transport._local)
    assert _counters(transport)["local_receive_drops"] == local_lost > 0

    # A leg is closed and opened again whenever its link flaps.
    transport.remove_link(1)
    assert _counters(transport)["leg_receive_drops"] == lost


class _Refuses:
    def __init__(self, error: OSError):
        self.error = error

    def sendto(self, *_args):
        raise self.error

    def close(self):
        pass


@pytest.mark.parametrize(
    ("error", "full"),
    [
        (BlockingIOError(errno.EAGAIN, "full"), 1),
        (OSError(errno.ENOBUFS, "full"), 1),
        (OSError(errno.ENETUNREACH, "gone"), 0),
    ],
)
def test_a_full_send_buffer_is_told_apart_from_a_dead_link(transport, error, full):
    real, transport._socks[1] = transport._socks[1], _Refuses(error)
    transport._send_on(1, b"frame")
    transport._socks[1] = real
    assert _counters(transport)["send_errors"] == 1
    assert _counters(transport)["send_buffer_full"] == full
    # A full buffer empties by itself within milliseconds. Only the other one is a leg
    # that has gone, and nothing would bring this one back before its next frame.
    assert (1 in transport._healthy_path_ids()) is bool(full)


def test_a_frame_a_full_buffer_refuses_goes_over_another_carrying_leg(transport):
    far = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    far.bind(("127.0.0.1", 0))
    far.settimeout(1)
    transport.add_link(LinkEndpoint(2, "second", None, far.getsockname(), weight=1))
    real, transport._socks[1] = (
        transport._socks[1],
        _Refuses(BlockingIOError(errno.EAGAIN, "full")),
    )
    try:
        for _ in range(4):
            assert transport.send_payload(b"x" * 1000) == 1
            far.recv(2048)
    finally:
        transport._socks[1] = real
        far.close()


def test_refused_frames_go_to_the_strongest_other_leg_not_to_the_first_in_the_list(transport):
    for path_id, weight in ((2, 10), (3, 40)):
        transport.add_link(LinkEndpoint(path_id, "leg", None, ("127.0.0.1", 9), weight=weight))
    tried = []
    transport._send_on = lambda path_id, _wire: tried.append(path_id) or path_id != 1
    assert transport._send_backup(7, b"x", {1}) == 3
    assert tried == [3]


def test_a_packet_that_cannot_reach_wireguard_is_counted(transport):
    real, transport._local = transport._local, _Refuses(BlockingIOError(errno.EAGAIN, "full"))
    transport._wg_peer = ("127.0.0.1", 9)
    transport._deliver_to_wireguard([b"one", b"two"])
    transport._local = real
    assert _counters(transport)["local_send_errors"] == 2
