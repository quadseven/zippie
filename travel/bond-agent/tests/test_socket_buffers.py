"""The bond's own sockets must not be where its packets are lost (#750)."""

from __future__ import annotations

import errno
import logging
import socket
import sys
from pathlib import Path

import pytest

from zippie import transport

pytestmark = pytest.mark.skipif(sys.platform != "linux", reason="Linux socket options")

SIZES = [
    (socket.SO_RCVBUF, "rmem_max", transport.RECEIVE_BUFFER_BYTES),
    (socket.SO_SNDBUF, "wmem_max", transport.SEND_BUFFER_BYTES),
]


@pytest.mark.parametrize(("option", "limit", "asked"), SIZES)
def test_a_real_socket_gets_the_size_asked_for_or_the_kernel_limit(option, limit, asked):
    kernel_limit = int(Path("/proc/sys/net/core", limit).read_text())
    with transport.make_udp_socket(None, ("127.0.0.1", 0)) as sock:
        got = sock.getsockopt(socket.SOL_SOCKET, option)
    # socket(7): the kernel doubles the value it is given, and getsockopt returns
    # the doubled one. Without CAP_NET_ADMIN it first cuts it to the limit.
    assert got in {2 * asked, 2 * min(asked, kernel_limit)}


class _Sock:
    """Answers like the kernel does with a limit of 212992 bytes."""

    def __init__(self, may_force: bool):
        self.may_force = may_force
        self.size: dict[int, int] = {}

    def setsockopt(self, _level, option, value):
        # asm-generic/socket.h: SO_SNDBUFFORCE is 32 and SO_RCVBUFFORCE is 33.
        forced = {32: socket.SO_SNDBUF, 33: socket.SO_RCVBUF}
        if option in forced:
            if not self.may_force:
                raise PermissionError(errno.EPERM, "Operation not permitted")
            self.size[forced[option]] = 2 * value
        else:
            self.size[option] = 2 * min(value, 212992)

    def getsockopt(self, _level, option):
        return self.size[option]


def test_a_process_that_may_goes_over_the_kernel_limit(caplog):
    sock = _Sock(may_force=True)
    with caplog.at_level(logging.INFO, logger=transport.log.name):
        transport.size_socket_buffers(sock, "eth9")
    assert sock.size == {
        socket.SO_RCVBUF: 2 * transport.RECEIVE_BUFFER_BYTES,
        socket.SO_SNDBUF: 2 * transport.SEND_BUFFER_BYTES,
    }
    assert [r.levelname for r in caplog.records] == ["INFO"]
    assert "eth9" in caplog.text


def test_a_smaller_size_than_asked_for_is_a_warning_with_the_real_size(caplog):
    sock = _Sock(may_force=False)
    transport.size_socket_buffers(sock, "eth9")
    assert sock.size[socket.SO_RCVBUF] == 2 * 212992
    assert [r.levelname for r in caplog.records] == ["WARNING"]
    assert str(2 * 212992) in caplog.text
