"""A stop and the running agent never leave a home route that no list names (#841).

The init script runs `zippie down` while the agent is still alive, then kills
it. The agent's next tick can start the tunnel again and pin the same address.
"""

from __future__ import annotations

import argparse
import subprocess
import threading
from pathlib import Path

import pytest

from zippie import cli, net, store, tunnel
from zippie.agent import BondAgent
from zippie.config import AgentConfig, Datapath, HomeConfig, PathConfig, PathMatch, PolicyConfig
from zippie.models import PathState
from zippie.store import HomeAddressStore, PinnedRoutesStore

_HOME = "203.0.113.10"
_OTHER = "203.0.113.20"


def _agent(tmp_path: Path) -> BondAgent:
    state_dir = tmp_path / "state"
    run_dir = tmp_path / "run"
    state_dir.mkdir()
    run_dir.mkdir()
    cfg = AgentConfig(
        home=HomeConfig(endpoint="home.example.com", server_public_key="SERVERKEY=="),
        policy=PolicyConfig(datapath=Datapath.PACKET),
        paths=[
            PathConfig(
                name="eth",
                tier=1,
                match=PathMatch(type="interface", interface="eth0"),
                private_key="leg-key",
                address_cidr="198.51.100.2/32",
            )
        ],
        state_dir=str(state_dir),
        run_dir=str(run_dir),
    )
    agent = BondAgent(cfg)
    agent.paths[0].interface = "eth0"
    agent.paths[0].state = PathState.UP
    agent.paths[0].effective_weight = 100
    return agent


def _cfg(tmp_path: Path, state_dir: Path) -> Path:
    path = tmp_path / "zippie.toml"
    path.write_text(
        f'[agent]\nstate_dir = "{state_dir}"\n[home]\n'
        'endpoint = "home.example.com"\nserver_public_key = "SERVERKEY=="\n',
        encoding="utf-8",
    )
    return path


def _stub_down(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(net, "ip_route_replace_multipath", lambda _hops: None)
    monkeypatch.setattr(net, "list_tunnel_interfaces", lambda _prefix: [])
    monkeypatch.setattr(net, "clear_link_tables", lambda _marks, _tables: None)
    monkeypatch.setattr(net, "clear_firewall", lambda: None)
    monkeypatch.setattr("zippie.bootstrap_probe.clear_probe_artifacts", lambda: None)
    monkeypatch.setattr(net, "dry_run", lambda: False)


def _arm(agent: BondAgent, monkeypatch: pytest.MonkeyPatch, kernel: set[str]) -> None:
    monkeypatch.setattr(agent, "_default_gw", lambda _iface: "192.0.2.1")
    monkeypatch.setattr(net, "pin_host_route", lambda ip, _dev, _gw: (kernel.add(ip), True)[1])
    monkeypatch.setattr(net, "unpin_host_route", lambda ip: kernel.discard(ip))
    monkeypatch.setattr(net, "write_wg_config", lambda *_a, **_k: None)
    monkeypatch.setattr(agent, "_ensure_bond_shaped", lambda: None)
    monkeypatch.setattr(
        net,
        "run_or_dry",
        lambda args, **_k: subprocess.CompletedProcess(args, 0, "", ""),
    )

    def _del(dest: str) -> None:
        kernel.discard(dest.removesuffix("/32"))

    monkeypatch.setattr(net, "del_host_route", _del)


def _stopped_then_ticked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[BondAgent, set[str]]:
    """Down has finished, the agent has run one more tick, and the process is still the one about to be killed."""
    agent = _agent(tmp_path)
    state_dir = Path(agent.config.state_dir)
    HomeAddressStore(state_dir).save(_HOME)
    kernel: set[str] = set()
    _arm(agent, monkeypatch, kernel)
    _stub_down(monkeypatch)
    agent._home_ip = _HOME
    agent._pin_packet_endpoint(allow_resolve=False)
    assert kernel == {_HOME}
    assert PinnedRoutesStore(state_dir).load() == [_HOME]

    assert cli.cmd_down(argparse.Namespace(config=str(_cfg(tmp_path, state_dir)))) == 0
    assert kernel == set()
    assert PinnedRoutesStore(state_dir).load() == []

    # The tunnel interface is gone, so this start is a real start. Production
    # clears the pin memo only in that case, then the same tick pins.
    monkeypatch.setattr(tunnel, "bring_up_if_needed", lambda *_a, **_k: True)
    agent._ensure_packet_tunnel()
    assert agent._pinned_packet_endpoint is None
    agent._pin_packet_endpoint(allow_resolve=False)
    return agent, kernel


def test_rebuilding_the_tunnel_after_a_stop_writes_the_home_route_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The address is written before the route is set, including when the agent still remembers it."""
    agent, kernel = _stopped_then_ticked(tmp_path, monkeypatch)
    state_dir = Path(agent.config.state_dir)
    assert kernel == {_HOME}
    assert PinnedRoutesStore(state_dir).load() == [_HOME], (
        "the route is installed again and pinned-home-routes does not name it"
    )


def test_a_later_stop_removes_the_route_a_rebuild_put_back(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A second stop has to remove that route. The saved home address is the fallback when the list does not name it."""
    agent, kernel = _stopped_then_ticked(tmp_path, monkeypatch)
    state_dir = Path(agent.config.state_dir)
    assert kernel == {_HOME}
    assert HomeAddressStore(state_dir).load() == _HOME

    assert cli.cmd_down(argparse.Namespace(config=str(_cfg(tmp_path, state_dir)))) == 0
    assert kernel == set(), (
        f"stop left {kernel} installed; the empty list hid the saved home address"
    )


def test_a_route_put_back_during_its_own_deletion_stays_on_the_list(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Down deletes each address from its first read. The agent can put that same address back before down rewrites the list.

    The rewrite then drops the address, and the kernel route from the put-back is still there.
    """
    agent = _agent(tmp_path)
    state_dir = Path(agent.config.state_dir)
    HomeAddressStore(state_dir).save(_OTHER)
    kernel: set[str] = set()
    _arm(agent, monkeypatch, kernel)
    _stub_down(monkeypatch)
    agent._home_ip = _OTHER
    agent._pin_packet_endpoint(allow_resolve=False)
    assert PinnedRoutesStore(state_dir).load() == [_OTHER]

    def _tick() -> None:
        agent._ensure_packet_tunnel()
        agent._pin_packet_endpoint(allow_resolve=False)

    monkeypatch.setattr(tunnel, "bring_up_if_needed", lambda *_a, **_k: True)
    tick = threading.Thread(target=_tick)

    def _del(dest: str) -> None:
        kernel.discard(dest.removesuffix("/32"))
        tick.start()
        tick.join(0.3)

    monkeypatch.setattr(net, "del_host_route", _del)
    assert cli.cmd_down(argparse.Namespace(config=str(_cfg(tmp_path, state_dir)))) == 0
    tick.join(5)
    assert not tick.is_alive()
    assert kernel == {_OTHER}
    listed = PinnedRoutesStore(state_dir).load()
    assert _OTHER in listed, f"list is {listed} while the kernel has {sorted(kernel)}"


def test_a_stop_goes_on_when_the_lock_stays_taken(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A hung agent must not hang the stop as well."""
    monkeypatch.setattr(store, "_LOCK_PAUSE_S", 0.001)
    _stub_down(monkeypatch)
    PinnedRoutesStore(tmp_path).save([_HOME])
    deleted: list[str] = []
    monkeypatch.setattr(net, "del_host_route", deleted.append)
    with PinnedRoutesStore(tmp_path).locked():
        cfg = str(_cfg(tmp_path, tmp_path))
        assert cli.cmd_down(argparse.Namespace(config=cfg)) == 0
    assert deleted == [f"{_HOME}/32"]
    assert "no lock on the pinned home routes" in caplog.text
    # The agent may set the route a moment later, so the next stop must find it.
    assert PinnedRoutesStore(tmp_path).load() == [_HOME]
