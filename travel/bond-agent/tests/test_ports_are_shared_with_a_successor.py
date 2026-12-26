"""A new version can open the ports of the one in service, and nobody else can (#802)."""

from __future__ import annotations

import errno
import socket
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

from zippie import transport
from zippie.home_transport import HomeTransportConfig, build_home_transport

REPO = Path(__file__).resolve().parents[3]
MANIFEST = REPO / "deploy/oke/zippie-home/zippie-home.yaml"

linux_only = pytest.mark.skipif(sys.platform != "linux", reason="Linux socket options")


def _join(address: tuple[str, int]) -> None:
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
        sock.bind(address)


@linux_only
def test_a_successor_joins_both_ports_of_a_running_home_end():
    home = build_home_transport(
        HomeTransportConfig(listen_addr=("127.0.0.1", 0), local_addr=("127.0.0.1", 0))
    )
    try:
        for sock in (home._local, home._socks[0]):
            _join(sock.getsockname())
    finally:
        home.close()


def _received(sock: socket.socket) -> int:
    sock.setblocking(False)
    count = 0
    while True:
        try:
            sock.recv(16)
        except BlockingIOError:
            return count
        count += 1


@linux_only
def test_a_successor_shares_the_packets_and_gives_them_all_back_when_it_ends():
    """The option is set after the bind, so this shows that the kernel still counts the
    running end as one of the group: socket(7) spreads datagrams over a group by their
    source, and a socket outside a group would get none beside the other, or all."""

    def send_from_64_ports() -> None:
        for _ in range(64):
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as source:
                source.sendto(b"x", running.getsockname())

    with transport.make_udp_socket(None, ("127.0.0.1", 0)) as running:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as successor:
            successor.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
            successor.bind(running.getsockname())
            send_from_64_ports()
            kept, taken = _received(running), _received(successor)
        assert kept > 0 and taken > 0 and kept + taken == 64
        send_from_64_ports()
        assert _received(running) == 64


@linux_only
def test_a_second_start_by_mistake_is_refused():
    # Both would open their ports the same way, so the kernel must not let them share.
    with transport.make_udp_socket(None, ("127.0.0.1", 0)) as running:
        with pytest.raises(OSError) as refused:
            transport.make_udp_socket(None, running.getsockname())
    # bind(2): EADDRINUSE, the given address is already in use.
    assert refused.value.errno == errno.EADDRINUSE


@linux_only
def test_a_travel_leg_has_a_port_a_successor_can_join_before_it_sends():
    with transport.make_udp_socket(None) as leg:
        assert leg.getsockname()[1] != 0
        _join(leg.getsockname())


def test_a_socket_that_cannot_be_shared_is_still_used(caplog):
    class Refuses:
        def setsockopt(self, *_args):
            raise OSError(errno.ENOPROTOOPT, "Protocol not available")

    transport.share_port(Refuses(), "eth9")
    assert "the port on eth9 cannot be shared" in caplog.text


@pytest.mark.parametrize(
    ("draws", "epoch"),
    [
        # Even is the version in service and odd its successor (#801). By hand: 7 is
        # 0b111 and becomes 0b110, 8 is even already, and 32 ones become 31 and a zero.
        (["00000007"], 6),
        (["00000008"], 8),
        (["ffffffff"], 0xFFFFFFFE),
        # 0 and 1 both become zero, which Go reads as "none was chosen", so the next
        # draw counts.
        (["00000000", "00000001", "0000000b"], 10),
    ],
)
def test_an_epoch_is_even_and_never_zero(monkeypatch, draws, epoch):
    left = [bytes.fromhex(draw) for draw in draws]
    monkeypatch.setattr(transport.os, "urandom", lambda n: left.pop(0))
    assert transport.new_epoch() == epoch
    assert not left


def _pod_script() -> str:
    """The shell script the home pod runs, out of the manifest."""
    text = MANIFEST.read_text(encoding="utf-8")
    start = text.index("            - |\n") + len("            - |\n")
    return textwrap.dedent(text[start : text.index("\n          env:\n", start)])


def test_stopping_the_home_pod_leaves_the_tunnel_up(tmp_path):
    """Runs the pod's real script with stand-ins for the programs it calls."""
    ran = tmp_path / "ran"
    ran.touch()
    programs = tmp_path / "bin"
    programs.mkdir()
    for name in ("apk", "install", "zippie-home"):
        program = programs / name
        program.write_text(f'#!/bin/sh\necho "{name} $*" >> "{ran}"\n')
        program.chmod(0o755)
    # The script's last act is to sleep, so this one says that it got there.
    asleep = tmp_path / "asleep"
    sleep = programs / "sleep"
    sleep.write_text(f'#!/bin/sh\ntouch "{asleep}"\nexec /bin/sleep 30\n')
    sleep.chmod(0o755)

    pod = subprocess.Popen(
        ["/bin/sh", "-c", _pod_script()],
        env={
            "PATH": f"{programs}:/usr/bin:/bin",
            "ZIPPIE_HOME_ENDPOINT": "home.example.com",
            "ZIPPIE_HOME_STATE": str(tmp_path),
            "ZIPPIE_HOME_PORTS": "51900",
        },
        start_new_session=True,
    )
    try:
        for _ in range(200):
            if asleep.exists():
                break
            assert pod.poll() is None, "the pod's script ended before it was stopped"
            subprocess.run(["/bin/sleep", "0.05"], check=True)
        assert asleep.exists()
        pod.terminate()
        assert pod.wait(timeout=10) == 0
    finally:
        subprocess.run(["/bin/kill", "-9", "--", f"-{pod.pid}"], check=False, capture_output=True)
    calls = [line for line in ran.read_text().splitlines() if line.startswith("zippie-home")]
    assert calls[1:] == ["zippie-home up --bounce-if-changed", "zippie-home show"]
