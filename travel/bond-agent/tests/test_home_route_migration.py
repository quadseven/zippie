"""Tests for early home re-resolve and persisted home route cleanup (#841).

Acceptance criteria of #841:
- Box 1 (early re-resolve when all direct links go silent, obeying backoff):
  `test_silent_direct_links_reresolve_early_with_backoff_and_ignore_relay`
- Box 2 (after address change one route is left, new set before old removed):
  `test_home_move_pins_new_before_unpinning_old`
- Box 3 (stop without a resolver removes every route the agent set, and no other):
  `test_down_removes_persisted_routes_without_resolver_and_falls_back_on_broken_cfg`
- Box 4 (an agent that was killed finds its routes again at the next start):
  `test_restarted_agent_recovers_routes_after_kill`

Additional hardening covered:
- Captive-portal private answer on early re-resolve keeps public IP and backs off:
  `test_a_login_page_answer_does_not_cost_the_good_route`
- Unremovable stale route backs off and warns once per address:
  `test_a_route_that_cannot_be_removed_is_not_tried_and_logged_every_tick`
- 841-R1: failed `ip route del` keeps the IP in the store; ESRCH ("No such process") does not.
- 841-R2: damaged/non-UTF-8 `pinned-home-routes` falls back to `home-ip`.
- 841-R3: concurrent `cmd_down` and agent pinning preserves the newly pinned live route.
- 841-R4: write-ahead persistence warns on read-only/full flash and STILL pins the live route.
- 841-R5: `inet_pton` rejects octal/hex IPv4 forms.
"""

from __future__ import annotations

import argparse
import subprocess
import threading
import time
from pathlib import Path

import pytest

from zippie import cli, net, store
from zippie.agent import _HOME_IP_FAIL_BACKOFF_INITIAL_S, _HOME_IP_TTL_S, BondAgent
from zippie.config import AgentConfig, Datapath, HomeConfig, PathConfig, PathMatch, PolicyConfig
from zippie.leg_verdict import PACKET_LINK_STALE_S
from zippie.models import PathState
from zippie.store import PinnedRoutesStore

# What a login page answers for every name: the factory address of its own router.
_LOGIN_PAGE = "192.168.1.1"  # leak-guard-allow: a factory default, no address of ours


class _FakeClock:
    def __init__(self, start: float = 1000.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class _FakeTransport:
    def __init__(self, ages: dict[int, float | None]) -> None:
        self.ages = ages

    def link_rx_age_s(self, pid: int) -> float | None:
        return self.ages.get(pid)


def _make_packet_agent(tmp_path: Path, *, with_relay: bool = False) -> BondAgent:
    state_dir = tmp_path / "state"
    run_dir = tmp_path / "run"
    state_dir.mkdir(exist_ok=True)
    run_dir.mkdir(exist_ok=True)
    paths = [
        PathConfig(name="eth", tier=1, match=PathMatch(type="interface", interface="eth0")),
        PathConfig(name="wifi", tier=1, match=PathMatch(type="interface", interface="apclix0")),
    ]
    if with_relay:
        paths.append(
            PathConfig(
                name="phone",
                tier=2,
                match=PathMatch(type="interface", interface="br-lan"),
                relay_endpoint="192.0.2.50:51999",
            )
        )
    cfg = AgentConfig(
        home=HomeConfig(endpoint="home.example.com", server_public_key="SERVERKEY=="),
        policy=PolicyConfig(datapath=Datapath.PACKET),
        paths=paths,
        state_dir=str(state_dir),
        run_dir=str(run_dir),
    )
    agent = BondAgent(cfg)
    agent.paths[0].interface = "eth0"
    agent.paths[0].state = PathState.UP
    agent.paths[0].effective_weight = 100
    agent._transport_ids = {"eth": 1, "wifi": 2}
    agent._transport_links = {1, 2}
    if with_relay:
        agent._transport_ids["phone"] = 3
        agent._transport_links.add(3)
    return agent


def _patch_down_stubs(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(net, "ip_route_replace_multipath", lambda _hops: None)
    monkeypatch.setattr(net, "list_tunnel_interfaces", lambda _prefix: [])
    monkeypatch.setattr(net, "clear_link_tables", lambda _marks, _tables: None)
    monkeypatch.setattr(net, "clear_firewall", lambda: None)
    monkeypatch.setattr("zippie.bootstrap_probe.clear_probe_artifacts", lambda: None)


def _write_cfg(tmp_path: Path, state_dir: Path) -> Path:
    cfg = tmp_path / "zippie.toml"
    cfg.write_text(
        f'[agent]\nstate_dir = "{state_dir}"\n[home]\n'
        'endpoint = "home.example.com"\nserver_public_key = "SERVERKEY=="\n'
    )
    return cfg


# --- AC1: early re-resolve when all direct links go silent, rate-limited by backoff


def test_silent_direct_links_reresolve_early_with_backoff_and_ignore_relay(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AC1 (#841): silent direct links re-resolve before TTL (even with live relay), obeying backoff."""
    clock = _FakeClock(1000.0)
    monkeypatch.setattr(time, "monotonic", clock)
    agent = _make_packet_agent(tmp_path, with_relay=True)
    # Direct links 1 & 2 silent; relay link 3 still fresh.
    agent._transport = _FakeTransport({1: PACKET_LINK_STALE_S + 5.0, 2: None, 3: 0.5})

    answers = iter(["203.0.113.10", "203.0.113.10", "203.0.113.10", "203.0.113.20"])
    calls: list[float] = []
    monkeypatch.setattr(net, "resolve_host", lambda _h: (calls.append(clock.now), next(answers))[1])

    assert agent._resolve_home_ip() == "203.0.113.10"
    assert len(calls) == 1

    # Within initial backoff window -> no second call yet.
    clock.advance(_HOME_IP_FAIL_BACKOFF_INITIAL_S - 1.0)
    assert agent._resolve_home_ip() == "203.0.113.10"
    assert len(calls) == 1

    # Past initial backoff (well inside 300s TTL) -> asks early; 1st unchanged sets 1x backoff.
    clock.advance(2.0)
    assert clock.now - 1000.0 < _HOME_IP_TTL_S
    assert agent._resolve_home_ip() == "203.0.113.10"
    assert len(calls) == 2

    # 2nd unchanged answer after 1x backoff -> doubles backoff to 2x.
    clock.advance(_HOME_IP_FAIL_BACKOFF_INITIAL_S + 1.0)
    assert agent._resolve_home_ip() == "203.0.113.10"
    assert len(calls) == 3

    # Must respect doubled (2x) backoff before asking again.
    clock.advance(_HOME_IP_FAIL_BACKOFF_INITIAL_S + 1.0)
    assert agent._resolve_home_ip() == "203.0.113.10"
    assert len(calls) == 3

    clock.advance(_HOME_IP_FAIL_BACKOFF_INITIAL_S)
    assert agent._resolve_home_ip() == "203.0.113.20"
    assert len(calls) == 4

    # Once a direct link answers, stays cached for the full TTL.
    agent._transport = _FakeTransport({1: 0.5, 2: None, 3: 0.5})
    clock.advance(_HOME_IP_TTL_S - 10.0)
    assert agent._resolve_home_ip() == "203.0.113.20"
    assert len(calls) == 4


# --- AC2 & AC4: new route set before old removed; write-ahead + killed-run recovery


def test_home_move_pins_new_before_unpinning_old(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AC2 (#841): after address change one route is left, and new /32 is set before old goes."""

    agent = _make_packet_agent(tmp_path)
    state_dir = Path(agent.config.state_dir)
    ops: list[tuple[str, str]] = []
    monkeypatch.setattr(agent, "_default_gw", lambda _i: "192.0.2.1")
    monkeypatch.setattr(
        net, "pin_host_route", lambda ip, _d, _g: (ops.append(("pin", ip)), True)[1]
    )
    monkeypatch.setattr(net, "unpin_host_route", lambda ip: ops.append(("unpin", ip)))

    agent._home_ip = "203.0.113.10"
    agent._pin_packet_endpoint(allow_resolve=False)
    agent._home_ip = "203.0.113.20"
    agent._pin_packet_endpoint(allow_resolve=False)

    assert ops == [("pin", "203.0.113.10"), ("pin", "203.0.113.20"), ("unpin", "203.0.113.10")]
    assert PinnedRoutesStore(state_dir).load() == ["203.0.113.20"]


def test_restarted_agent_recovers_routes_after_kill(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AC4 (#841): an agent that was killed finds its routes again at the next start."""

    state_dir = tmp_path / "state"
    state_dir.mkdir(exist_ok=True)
    PinnedRoutesStore(state_dir).save(["203.0.113.10", "203.0.113.20"])
    ops: list[tuple[str, str]] = []
    restarted = _make_packet_agent(tmp_path)
    monkeypatch.setattr(restarted, "_default_gw", lambda _i: "192.0.2.1")
    monkeypatch.setattr(
        net, "pin_host_route", lambda ip, _d, _g: (ops.append(("pin", ip)), True)[1]
    )
    monkeypatch.setattr(net, "unpin_host_route", lambda ip: ops.append(("unpin", ip)))

    restarted._home_ip = "203.0.113.30"
    restarted._pin_packet_endpoint(allow_resolve=False)
    assert ops == [
        ("pin", "203.0.113.30"),
        ("unpin", "203.0.113.10"),
        ("unpin", "203.0.113.20"),
    ]
    assert PinnedRoutesStore(state_dir).load() == ["203.0.113.30"]


# --- AC3: zippie down without resolver removes persisted routes and no other


def test_down_removes_persisted_routes_without_resolver_and_falls_back_on_broken_cfg(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AC3 (#841): `zippie down` needs no DNS, removes every persisted /32, and tolerates broken toml."""

    state_dir = tmp_path / "state"
    state_dir.mkdir()
    store = PinnedRoutesStore(state_dir)
    store.save(["203.0.113.10", "203.0.113.20"])
    cfg_path = _write_cfg(tmp_path, state_dir)

    deleted: list[str] = []
    _patch_down_stubs(monkeypatch)
    monkeypatch.setattr(net, "resolve_host", lambda _h: (_ for _ in ()).throw(OSError("DNS down")))
    monkeypatch.setattr(net, "del_host_route", lambda dest: deleted.append(dest))

    assert cli.cmd_down(argparse.Namespace(config=str(cfg_path))) == 0
    assert deleted == ["203.0.113.10/32", "203.0.113.20/32"]
    assert store.load() == []

    # Broken config falls back to AgentConfig.state_dir.
    default_state = tmp_path / "default-state"
    default_state.mkdir()
    PinnedRoutesStore(default_state).save(["203.0.113.99"])
    monkeypatch.setattr(AgentConfig, "state_dir", str(default_state), raising=False)
    bad_cfg = tmp_path / "broken.toml"
    bad_cfg.write_text("not = [valid toml\n")
    deleted.clear()
    assert cli.cmd_down(argparse.Namespace(config=str(bad_cfg))) == 0
    assert deleted == ["203.0.113.99/32"]


# --- Round-2 hardening: R1, R2, R3, R4, R5


def test_r1_failed_ip_route_del_keeps_address_while_esrch_removes_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """841-R1: EPERM keeps IP in pinned-home-routes; ESRCH ('No such process') clears it."""

    state_dir = tmp_path / "state"
    state_dir.mkdir()
    store = PinnedRoutesStore(state_dir)
    store.save(["203.0.113.10", "203.0.113.11"])
    cfg_path = _write_cfg(tmp_path, state_dir)
    _patch_down_stubs(monkeypatch)
    monkeypatch.setattr(net, "dry_run", lambda: False)

    def fake_run(args, **kwargs):
        if args == ["ip", "route", "del", "203.0.113.10/32"]:
            return subprocess.CompletedProcess(
                args, 2, "", "RTNETLINK answers: Operation not permitted\n"
            )
        if args == ["ip", "route", "del", "203.0.113.11/32"]:
            return subprocess.CompletedProcess(args, 2, "", "RTNETLINK answers: No such process\n")
        return subprocess.CompletedProcess(args, 0, "", "")

    monkeypatch.setattr(subprocess, "run", fake_run)
    cli.cmd_down(argparse.Namespace(config=str(cfg_path)))
    assert store.load() == ["203.0.113.10"]


def test_r2_r5_damaged_store_falls_back_to_home_ip_and_inet_pton_rejects_octal_hex(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """841-R2 + 841-R5: non-UTF-8 store falls back to home-ip; inet_pton rejects octal/hex."""
    from zippie.store import HomeAddressStore, PinnedRoutesStore

    state_dir = tmp_path / "state"
    state_dir.mkdir()
    HomeAddressStore(state_dir).save("203.0.113.10")
    store = PinnedRoutesStore(state_dir)
    store.path.write_bytes(b"\xff\xfe\x00\x80")

    deleted: list[str] = []
    _patch_down_stubs(monkeypatch)
    monkeypatch.setattr(net, "del_host_route", lambda dest: deleted.append(dest))
    cli.cmd_down(argparse.Namespace(config=str(_write_cfg(tmp_path, state_dir))))
    assert deleted == ["203.0.113.10/32"]

    store.path.write_text("010.0.0.1\n203.0.113.0x10\n203.0.113.10\n", encoding="utf-8")
    assert store.load() == ["203.0.113.10"]


def test_r3_r4_ro_flash_warns_and_still_pins_and_concurrent_down_keeps_new_route(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """841-R4 + 841-R3: RO flash still pins live route; concurrent down keeps newly pinned route."""

    agent = _make_packet_agent(tmp_path)
    state_dir = Path(agent.config.state_dir)
    pinned: list[str] = []
    monkeypatch.setattr(agent, "_default_gw", lambda _i: "192.0.2.1")
    monkeypatch.setattr(net, "pin_host_route", lambda ip, _d, _g: (pinned.append(ip), True)[1])

    # 841-R4: read-only flash warns but STILL pins the live route.
    state_dir.chmod(0o555)
    try:
        agent._home_ip = "203.0.113.10"
        agent._pin_packet_endpoint(allow_resolve=False)
    finally:
        state_dir.chmod(0o755)
    assert pinned == ["203.0.113.10"]

    # 841-R3: concurrent agent pin during cmd_down is preserved on disk.
    store = PinnedRoutesStore(state_dir)
    store.save(["203.0.113.10"])
    agent._pinned_home_routes = ["203.0.113.10"]
    kernel: set[str] = {"203.0.113.10"}
    monkeypatch.setattr(net, "pin_host_route", lambda ip, _d, _g: (kernel.add(ip), True)[1])
    monkeypatch.setattr(net, "unpin_host_route", lambda ip: kernel.discard(ip))
    _patch_down_stubs(monkeypatch)

    agent._home_ip = "203.0.113.20"
    tick = threading.Thread(target=agent._pin_packet_endpoint, kwargs={"allow_resolve": False})

    def racing_del(dest: str) -> None:
        kernel.discard(dest.removesuffix("/32"))
        tick.start()
        tick.join(0.3)

    monkeypatch.setattr(net, "del_host_route", racing_del)
    cli.cmd_down(argparse.Namespace(config=str(_write_cfg(tmp_path, state_dir))))
    tick.join(5)
    assert kernel == {"203.0.113.20"} == set(store.load())


# --- Captive-portal private answer on early re-resolve & unremovable route backoff


def test_a_login_page_answer_does_not_cost_the_good_route(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Private DNS answer during early re-resolve keeps public IP and backs off; 5-min TTL unchanged."""
    clock = _FakeClock(1000.0)
    monkeypatch.setattr(time, "monotonic", clock)
    agent = _make_packet_agent(tmp_path)
    agent._transport = _FakeTransport({1: 0.1, 2: 0.1})
    answers = iter(["203.0.113.10", _LOGIN_PAGE, _LOGIN_PAGE, "203.0.113.20", _LOGIN_PAGE])
    resolve_calls: list[float] = []
    monkeypatch.setattr(
        net, "resolve_host", lambda _h: (resolve_calls.append(clock.now), next(answers))[1]
    )
    calls: list[tuple[str, str]] = []
    monkeypatch.setattr(
        net, "pin_host_route", lambda ip, _d, _g: (calls.append(("pin", ip)), True)[1]
    )
    monkeypatch.setattr(net, "unpin_host_route", lambda ip: calls.append(("unpin", ip)))
    monkeypatch.setattr(agent, "_default_gw", lambda _i: "192.0.2.1")

    agent._pin_packet_endpoint()
    agent._transport.ages = {1: 99.0, 2: 99.0}
    clock.advance(30)
    agent._pin_packet_endpoint()
    assert agent._home_ip == "203.0.113.10"
    assert ("unpin", "203.0.113.10") not in calls
    assert len(resolve_calls) == 2

    # Backoff suppresses immediate retry, then a second private answer doubles backoff.
    clock.advance(_HOME_IP_FAIL_BACKOFF_INITIAL_S - 1.0)
    agent._pin_packet_endpoint()
    assert len(resolve_calls) == 2

    clock.advance(2.0)
    agent._pin_packet_endpoint()
    assert agent._home_ip == "203.0.113.10"
    assert len(resolve_calls) == 3

    clock.advance(_HOME_IP_FAIL_BACKOFF_INITIAL_S + 1.0)
    agent._pin_packet_endpoint()
    assert len(resolve_calls) == 3

    # Once real public address returns after 2x backoff, agent migrates cleanly.
    clock.advance(_HOME_IP_FAIL_BACKOFF_INITIAL_S)
    agent._pin_packet_endpoint()
    assert agent._home_ip == "203.0.113.20"
    assert ("unpin", "203.0.113.10") in calls

    # Normal 5-minute TTL path is unchanged (private answer after TTL is still dialed).
    agent._transport.ages = {1: 0.1, 2: 0.1}
    clock.advance(_HOME_IP_TTL_S + 1.0)
    assert agent._resolve_home_ip() == _LOGIN_PAGE


def test_a_route_that_cannot_be_removed_is_not_tried_and_logged_every_tick(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Failed stale-route removal backs off exponentially, avoids re-pinning, and warns once per IP."""
    clock = _FakeClock(1000.0)
    monkeypatch.setattr(time, "monotonic", clock)
    agent = _make_packet_agent(tmp_path)
    agent._transport = _FakeTransport({1: 0.1, 2: 0.1})
    answers = iter(["203.0.113.10", "203.0.113.20"] + ["203.0.113.20"] * 50)
    monkeypatch.setattr(net, "resolve_host", lambda _h: next(answers))
    pins: list[str] = []
    unpin_tries: list[float] = []
    monkeypatch.setattr(net, "pin_host_route", lambda ip, _d, _g: (pins.append(ip), True)[1])

    def bad_unpin(ip: str) -> None:
        unpin_tries.append(clock.now)
        raise net.NetError(f"ip route del {ip}/32 failed (rc=2)")

    monkeypatch.setattr(net, "unpin_host_route", bad_unpin)
    monkeypatch.setattr(agent, "_default_gw", lambda _i: "192.0.2.1")

    agent._pin_packet_endpoint()
    clock.advance(_HOME_IP_TTL_S + 1.0)
    for _ in range(20):
        agent._pin_packet_endpoint()
        clock.advance(2.0)

    warns = [r for r in caplog.records if "could not unpin" in r.getMessage()]
    assert len(warns) == 1, f"expected 1 warning per address, got {len(warns)}"
    assert pins == ["203.0.113.10", "203.0.113.20"]
    assert len(unpin_tries) == 2, (
        f"expected exponential backoff (2 tries in 40s), got {unpin_tries}"
    )

    # After 2x backoff expires and kernel allows removal, the stale route is finally cleared.
    monkeypatch.setattr(net, "unpin_host_route", lambda _ip: unpin_tries.append(clock.now))
    clock.advance(_HOME_IP_FAIL_BACKOFF_INITIAL_S * 2)
    agent._pin_packet_endpoint()
    assert agent._pinned_home_routes == ["203.0.113.20"]


def test_a_stop_and_an_agent_writing_together_lose_no_route(tmp_path, monkeypatch):
    """The init script runs `zippie down` while the agent still runs, so both write the list.

    The stop has read the list and is about to write it when the agent adds a route.
    """
    PinnedRoutesStore(tmp_path).save(["203.0.113.10"])
    real_write = store._atomic_write
    stop_has_read, agent_has_added = threading.Event(), threading.Event()

    def slow_stop(path, text):
        if threading.current_thread().name == "stop":
            stop_has_read.set()
            agent_has_added.wait(0.5)
        real_write(path, text)

    monkeypatch.setattr(store, "_atomic_write", slow_stop)
    stop = threading.Thread(
        name="stop", target=lambda: PinnedRoutesStore(tmp_path).remove(["203.0.113.10"])
    )
    stop.start()
    assert stop_has_read.wait(5)
    PinnedRoutesStore(tmp_path).add("203.0.113.20")
    agent_has_added.set()
    stop.join(5)
    assert PinnedRoutesStore(tmp_path).load() == ["203.0.113.20"]
