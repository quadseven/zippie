"""Regression tests for BondAgent._reconcile_link and Transport.add_link.

Covers:
  - Transient OSError during socket bind does not strand pid in _transport_links;
    the next sync_transport() pass retries and attaches cleanly.
  - Interface swaps (e.g. apclix0 -> apcli0) drop the old socket and rebind to
    the new device instead of staying pinned to the stale interface.
  - Combined interface swap + transient OSError on rebuild removes the stale
    socket and leaves pid out of _transport_links until the next pass succeeds.
"""

from __future__ import annotations

import errno
from pathlib import Path

from zippie.agent import BondAgent
from zippie.config import parse_config
from zippie.datapath_port import PythonDatapath
from zippie.models import PathState
from zippie.transport import Transport


class _FakeSocket:
    def __init__(self, device: str | None = None, bind: tuple[str, int] | None = None) -> None:
        self.device = device
        self.bind = bind
        self.closed = False
        self.sent: list[tuple[bytes, tuple[str, int]]] = []

    def sendto(self, data: bytes, addr: tuple[str, int]) -> int:
        self.sent.append((data, addr))
        return len(data)

    def recvfrom(self, _n: int) -> tuple[bytes, tuple[str, int]]:
        raise BlockingIOError()

    def setblocking(self, _flag: bool) -> None:
        pass

    def close(self) -> None:
        self.closed = True

    def fileno(self) -> int:
        return -1

    def getsockname(self) -> tuple[str, int]:
        return self.bind or ("127.0.0.1", 0)


class _FakeSelector:
    def __init__(self) -> None:
        self.registered: dict[int, tuple[object, object]] = {}

    def register(self, fileobj: object, _events: int, data: object) -> None:
        self.registered[id(fileobj)] = (fileobj, data)

    def unregister(self, fileobj: object) -> None:
        self.registered.pop(id(fileobj), None)

    def select(self, _timeout: float = 0.0) -> list[object]:
        return []

    def close(self) -> None:
        self.registered.clear()


def _make_agent(tmp_path: Path, interface: str = "apclix0") -> BondAgent:
    cfg = parse_config(
        {
            "agent": {
                "private_key": "cGtleQ==",
                "state_dir": str(tmp_path / "state"),
                "run_dir": str(tmp_path / "run"),
            },
            "home": {
                "endpoint": "home.example:51900",
                "server_public_key": "c2VydmVy",
                "address_cidr": "198.51.100.10/24",
                "ports": [51900],
            },
            "policy": {
                "datapath": "packet",
                "transport_port": 51830,
                "home_port": 51902,
                "mode": "aggregate",
            },
            "paths": [
                {
                    "name": "wifi",
                    "interface": interface,
                    "mtu": 1420,
                }
            ],
        }
    )
    agent = BondAgent(cfg)
    agent.prepare_dirs()
    agent._home_ip = "203.0.113.9"
    agent.paths[0].interface = interface
    agent.paths[0].state = PathState.UP
    agent.paths[0].effective_weight = 100
    return agent


class _RecordingSocketFactory:
    def __init__(self, fail_device: str | None = None, fail_count: int = 0) -> None:
        self._fail_device = fail_device
        self._remaining_failures = fail_count
        self.created: list[_FakeSocket] = []

    def __call__(
        self, device: str | None = None, bind: tuple[str, int] | None = None
    ) -> _FakeSocket:
        if device == self._fail_device and self._remaining_failures > 0:
            self._remaining_failures -= 1
            raise OSError(errno.ENODEV, "No such device")
        sock = _FakeSocket(device, bind)
        self.created.append(sock)
        return sock

    def created_devices(self) -> list[str | None]:
        return [sock.device for sock in self.created]


def _make_harness(
    tmp_path: Path,
    interface: str = "apclix0",
    *,
    fail_device: str | None = None,
    fail_count: int = 0,
) -> tuple[BondAgent, Transport, _RecordingSocketFactory]:
    agent = _make_agent(tmp_path, interface=interface)
    factory = _RecordingSocketFactory(fail_device=fail_device, fail_count=fail_count)
    transport = Transport(
        ("127.0.0.1", 51830),
        socket_factory=factory,
        selector_factory=_FakeSelector,
    )
    agent._transport = PythonDatapath(transport)
    return agent, transport, factory


def _assert_unattached(agent: BondAgent, transport: Transport) -> None:
    assert agent._transport_links == set()
    assert agent._link_remotes == {}
    assert agent._link_devices == {}
    assert transport._socks == {}
    assert transport._links == {}


def _assert_attached(
    agent: BondAgent,
    transport: Transport,
    *,
    pid: int,
    device: str,
    remote: tuple[str, int],
) -> _FakeSocket:
    assert agent._transport_links == {pid}
    assert agent._link_remotes == {pid: remote}
    assert agent._link_devices == {pid: device}
    assert set(transport._socks.keys()) == {pid}
    assert transport._links[pid].device == device
    sock = transport._socks[pid]
    assert sock.device == device
    assert sock.closed is False
    return sock


def test_transient_enodev_on_add_link_retries_and_attaches(tmp_path: Path) -> None:
    """First sync_transport() hits ENODEV; pid must not enter _transport_links
    and must attach cleanly on the next pass."""
    agent, transport, factory = _make_harness(
        tmp_path, interface="apclix0", fail_device="apclix0", fail_count=1
    )

    # First pass: socket bind fails with ENODEV.
    agent.sync_transport()
    assert agent._transport_ids["wifi"] == 0
    _assert_unattached(agent, transport)
    assert factory.created_devices() == [None]

    # Second pass: device is ready, link attaches cleanly.
    agent.sync_transport()
    _assert_attached(
        agent,
        transport,
        pid=0,
        device="apclix0",
        remote=("203.0.113.9", 51902),
    )
    assert factory.created_devices() == [None, "apclix0"]

    transport.close()


def test_interface_swap_rebuilds_socket_on_new_device(tmp_path: Path) -> None:
    """Swapping path.interface from apclix0 to apcli0 closes the stale socket
    and binds a new socket on apcli0."""
    agent, transport, factory = _make_harness(tmp_path, interface="apclix0")

    # Initial attach on apclix0.
    agent.sync_transport()
    old_sock = _assert_attached(
        agent,
        transport,
        pid=0,
        device="apclix0",
        remote=("203.0.113.9", 51902),
    )

    # Swap interface to apcli0 and reconcile.
    agent.paths[0].interface = "apcli0"
    agent.sync_transport()
    new_sock = _assert_attached(
        agent,
        transport,
        pid=0,
        device="apcli0",
        remote=("203.0.113.9", 51902),
    )
    assert old_sock.closed is True
    assert new_sock is not old_sock
    assert factory.created_devices() == [None, "apclix0", "apcli0"]

    transport.close()


def test_interface_swap_with_transient_oserror_drops_stale_and_recovers(tmp_path: Path) -> None:
    """Swapping apclix0 -> apcli0 when apcli0 transiently raises ENODEV must
    drop the stale apclix0 socket, leave pid out of _transport_links, and bind
    apcli0 on the following pass."""
    agent, transport, factory = _make_harness(
        tmp_path, interface="apclix0", fail_device="apcli0", fail_count=1
    )

    # Initial attach on apclix0.
    agent.sync_transport()
    old_sock = _assert_attached(
        agent,
        transport,
        pid=0,
        device="apclix0",
        remote=("203.0.113.9", 51902),
    )

    # Swap to apcli0; rebuild hits transient ENODEV.
    agent.paths[0].interface = "apcli0"
    agent.sync_transport()
    assert old_sock.closed is True
    _assert_unattached(agent, transport)

    # Next pass: apcli0 is ready and attaches cleanly.
    agent.sync_transport()
    new_sock = _assert_attached(
        agent,
        transport,
        pid=0,
        device="apcli0",
        remote=("203.0.113.9", 51902),
    )
    assert new_sock is not old_sock
    assert factory.created_devices() == [None, "apclix0", "apcli0"]

    transport.close()
