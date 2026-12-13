"""Regression tests for DNS hang resilience.

Covers exponential failure backoff on home endpoint lookups, keeping DNS
resolution outside BondAgent._lock, and bounding/deduplicating pb-resolve
daemon threads with slot recovery.
"""

from __future__ import annotations

import socket
import threading
import time
from pathlib import Path

import pytest

from zippie import net
from zippie.agent import BondAgent
from zippie.models import (
    AgentConfig,
    Datapath,
    HomeConfig,
    PathConfig,
    PathMatch,
    PathState,
    PolicyConfig,
)


class _FakeClock:
    def __init__(self, start: float = 1000.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class _ResolveSpy:
    def __init__(
        self,
        agent: BondAgent,
        *,
        result: str | None = None,
        error: Exception | None = None,
    ) -> None:
        self.agent = agent
        self.result = result
        self.error = error
        self.calls: list[tuple[str, bool]] = []

    def __call__(self, host: str, **_kw: object) -> str:
        self.calls.append((host, self.agent._lock.locked()))
        if self.error is not None:
            raise self.error
        return self.result or ""


class _HangingGethostbyname:
    def __init__(self, result: str = "203.0.113.33") -> None:
        self.result = result
        self.release = threading.Event()
        self.started = threading.Event()
        self.calls: list[str] = []
        self._lock = threading.Lock()

    def __call__(self, host: str) -> str:
        with self._lock:
            self.calls.append(host)
        self.started.set()
        self.release.wait(timeout=5.0)
        return self.result


def _make_agent(tmp_path: Path, *, seed_ip: str | None = "203.0.113.33") -> BondAgent:
    if seed_ip is not None:
        (tmp_path / "home-ip").write_text(f"{seed_ip}\n")
    cfg = AgentConfig(
        policy=PolicyConfig(datapath=Datapath.PACKET),
        state_dir=str(tmp_path),
        home=HomeConfig(endpoint="home.example.com"),
        paths=[
            PathConfig(name="eth", tier=1, match=PathMatch(type="interface", interface="eth0")),
            PathConfig(
                name="wifi",
                tier=1,
                match=PathMatch(type="interface", interface="apclix0"),
            ),
        ],
    )
    agent = BondAgent(cfg)
    agent.paths[0].interface = "eth0"
    agent.paths[0].state = PathState.UP
    agent.paths[0].effective_weight = 100
    agent.paths[1].interface = "apclix0"
    agent.paths[1].state = PathState.UP
    agent.paths[1].effective_weight = 50
    return agent


def _wait_for_inflight_drain(timeout: float = 2.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        with net._RESOLVE_LOCK:
            if not net._INFLIGHT_RESOLVERS:
                return
        time.sleep(0.01)


def _active_resolve_threads() -> list[threading.Thread]:
    return [t for t in threading.enumerate() if t.name == "pb-resolve" and t.is_alive()]


def test_dns_resolve_timeout_is_two_seconds() -> None:
    assert net.DNS_RESOLVE_TIMEOUT_S == 2.0


def test_dns_failure_backoff_prevents_repeated_lookups_in_same_tick(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    agent = _make_agent(tmp_path)
    spy = _ResolveSpy(agent, error=net.NetError("cannot resolve home.example.com: timed out"))
    monkeypatch.setattr(net, "dry_run", lambda: True)
    monkeypatch.setattr(net, "resolve_host", spy)

    agent.apply_policy()
    agent._resolve_home_ip()
    agent._resolve_home_ip()

    assert len(spy.calls) == 1
    assert spy.calls[0] == ("home.example.com", False)
    assert agent._home_ip == "203.0.113.33"


def test_dns_failure_backoff_grows_exponentially_caps_and_recovers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = _FakeClock(start=1000.0)
    agent = _make_agent(tmp_path, seed_ip=None)
    spy = _ResolveSpy(agent, error=net.NetError("timed out"))
    monkeypatch.setattr(time, "monotonic", clock)
    monkeypatch.setattr(net, "dry_run", lambda: True)
    monkeypatch.setattr(net, "resolve_host", spy)

    # First failure schedules a 15.0 s backoff and returns None on cold boot.
    assert agent._resolve_home_ip() is None
    assert len(spy.calls) == 1
    assert agent._home_ip_retry_at == 1015.0

    # Calls before retry_at are suppressed.
    clock.advance(14.9)
    assert agent._resolve_home_ip() is None
    assert len(spy.calls) == 1

    # Second failure (empty result) doubles backoff to 30.0 s.
    spy.error = None
    spy.result = ""
    clock.advance(0.1)
    assert agent._resolve_home_ip() is None
    assert len(spy.calls) == 2
    assert agent._home_ip_retry_at == 1045.0

    # Repeated failures cap at 300.0 s (60, 120, 240, 300).
    for expected_delay in (60.0, 120.0, 240.0, 300.0):
        clock.now = agent._home_ip_retry_at
        agent._resolve_home_ip()
        assert agent._home_ip_retry_at == clock.now + expected_delay

    # Recovery after backoff resets streak and retry_at.
    spy.result = "203.0.113.44"
    clock.now = agent._home_ip_retry_at
    assert agent._resolve_home_ip() == "203.0.113.44"
    assert agent._home_ip_fail_streak == 0
    assert agent._home_ip_retry_at == float("-inf")


def test_no_blocking_dns_resolution_while_holding_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    agent = _make_agent(tmp_path)
    spy = _ResolveSpy(agent, error=net.NetError("timed out"))
    monkeypatch.setattr(net, "dry_run", lambda: True)
    monkeypatch.setattr(net, "resolve_host", spy)
    monkeypatch.setattr(agent, "_default_gw", lambda _iface: "192.0.2.1")
    monkeypatch.setattr(net, "pin_host_route", lambda *_a: True)
    monkeypatch.setattr(net, "netifd_renew", lambda _iface: None)

    agent.apply_policy()
    with agent._lock:
        agent._nexthops()
    agent._on_uplink_addr_loss("eth0")
    agent._on_uplink_route_loss("apclix0")

    assert spy.calls == [("home.example.com", False)]


def test_pin_packet_endpoint_allow_resolve_controls_lookup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    agent = _make_agent(tmp_path, seed_ip="203.0.113.33")
    spy = _ResolveSpy(agent, result="203.0.113.88")
    pins: list[tuple[str, str, str | None]] = []
    monkeypatch.setattr(net, "dry_run", lambda: True)
    monkeypatch.setattr(net, "resolve_host", spy)
    monkeypatch.setattr(agent, "_default_gw", lambda _iface: "192.0.2.1")
    monkeypatch.setattr(
        net, "pin_host_route", lambda ip, dev, gw: pins.append((ip, dev, gw)) or True
    )

    agent._pin_packet_endpoint(allow_resolve=False)
    assert spy.calls == []
    assert pins[-1] == ("203.0.113.33", "eth0", "192.0.2.1")

    agent._pin_packet_endpoint()
    assert spy.calls == [("home.example.com", False)]
    assert pins[-1] == ("203.0.113.88", "eth0", "192.0.2.1")


def test_hanging_dns_resolver_bounds_pb_resolve_threads_and_recovers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    hanger = _HangingGethostbyname(result="203.0.113.33")
    monkeypatch.setattr(socket, "gethostbyname", hanger)
    try:
        for idx in range(6):
            with pytest.raises(net.NetError):
                net.resolve_host(f"hang-{idx}.example.com", timeout=0.05)

        assert hanger.started.is_set()
        assert len(_active_resolve_threads()) <= 2
        assert len(hanger.calls) == 2

        # Third distinct host fails fast without waiting for timeout.
        t0 = time.monotonic()
        with pytest.raises(net.NetError, match="already in flight"):
            net.resolve_host("overflow.example.com", timeout=1.0)
        assert time.monotonic() - t0 < 0.2
    finally:
        hanger.release.set()
        _wait_for_inflight_drain()

    # Once hung threads exit, slots are released and lookups succeed again.
    monkeypatch.setattr(socket, "gethostbyname", lambda _host: "203.0.113.77")
    assert net.resolve_host("recovered.example.com", timeout=0.5) == "203.0.113.77"


def _resolve_into(host: str, results: list[str], errors: list[BaseException]) -> None:
    try:
        results.append(net.resolve_host(host, timeout=1.0))
    except BaseException as exc:  # noqa: BLE001
        errors.append(exc)


def test_concurrent_same_host_lookups_deduplicate_onto_one_worker(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    hanger = _HangingGethostbyname(result="203.0.113.55")
    monkeypatch.setattr(socket, "gethostbyname", hanger)
    results: list[str] = []
    errors: list[BaseException] = []

    t1 = threading.Thread(target=_resolve_into, args=("same.example.com", results, errors))
    t2 = threading.Thread(target=_resolve_into, args=("same.example.com", results, errors))
    try:
        t1.start()
        assert hanger.started.wait(timeout=1.0)
        t2.start()
        time.sleep(0.05)
        assert len(hanger.calls) == 1
        assert len(_active_resolve_threads()) == 1
        hanger.release.set()
        t1.join(timeout=2.0)
        t2.join(timeout=2.0)
    finally:
        hanger.release.set()
        _wait_for_inflight_drain()

    assert errors == []
    assert results == ["203.0.113.55", "203.0.113.55"]
