"""An uplink that keeps its link but loses its route is repaired in packet mode."""

from __future__ import annotations

import copy
import json
import subprocess
import threading
import time

import pytest

from zippie import net
from zippie.agent import BondAgent
from zippie.config import parse_config
from zippie.uplink_repair import UplinkRepair

WELL = {"available": True, "autostart": True}


class FakeNetifd:
    def __init__(self):
        self.state = dict(WELL)
        self.up_works = True
        self.calls = []

    def logical_for(self, iface):
        self.calls.append(("find", iface))
        return "wwan"

    def status(self, logical):
        assert logical == "wwan"
        return self.state

    def renew(self, logical):
        self.calls.append("renew")

    def restart(self, logical):
        self.calls.append("restart")
        return self.up_works

    def up(self, logical):
        self.calls.append("up")
        return self.up_works


def _known_leg():
    host = FakeNetifd()
    repair = UplinkRepair(host)
    repair.check("a", "wlan0", has_route=True, answering=True, now=0.0)
    assert host.calls == [("find", "wlan0")]
    host.calls.clear()
    return repair, host


def _lose(repair, host, start, seconds, **facts):
    """Lose the interface at `start` and pass once a second; when each step came."""
    steps = []
    for second in range(seconds + 1):
        before = len(host.calls)
        facts = {"has_route": False, "answering": False, **facts}
        settled = repair.settled("a", None, now=start + second, **facts)
        state = copy.deepcopy(repair._uplinks)
        repair.check("a", None, now=start + second, **facts)
        assert not settled or (repair._uplinks == state and len(host.calls) == before)
        steps += [(second, call) for call in host.calls[before:]]
    return steps


def test_a_lost_route_gets_a_renew_then_restarts_with_growing_waits():
    repair, host = _known_leg()
    assert _lose(repair, host, 10.0, 1200) == [
        (15, "renew"),
        (45, "restart"),
        (120, "restart"),
        (270, "restart"),
        (570, "restart"),
        (870, "restart"),
        (1170, "restart"),
    ]


def test_a_route_that_is_back_ends_the_repair_and_the_next_loss_starts_over():
    repair, host = _known_leg()
    _lose(repair, host, 10.0, 50)
    host.calls.clear()
    for now in range(100, 400):
        repair.check("a", "wlan0", has_route=True, answering=True, now=float(now))
    assert host.calls == [], "nothing is asked while the uplink is well"
    assert _lose(repair, host, 500.0, 20) == [(15, "renew")]


@pytest.mark.parametrize(
    "state",
    [
        pytest.param({"available": True, "autostart": False}, id="taken down on purpose"),
        pytest.param({"available": False, "autostart": True}, id="no link"),
        pytest.param(None, id="gone from the configuration"),
    ],
)
def test_an_interface_that_cannot_or_must_not_come_up_is_left_alone(state):
    repair, host = _known_leg()
    host.state = state
    assert _lose(repair, host, 10.0, 600) == []
    host.state = dict(WELL)
    assert _lose(repair, host, 611.0, 20)[0][1] == "renew", "looked at again later"


def test_a_leg_that_still_answers_is_not_touched():
    repair, host = _known_leg()
    assert _lose(repair, host, 10.0, 600, answering=True) == []


def test_a_leg_that_never_had_a_route_is_not_touched():
    host = FakeNetifd()
    assert _lose(UplinkRepair(host), host, 0.0, 600) == []


def test_an_interface_the_repair_took_down_is_brought_up_again():
    """`down` clears autostart. A failed `up` must not read as somebody's choice."""
    repair, host = _known_leg()
    host.up_works = False
    _lose(repair, host, 10.0, 45)
    assert host.calls == ["renew", "restart"]
    host.state = {"available": True, "autostart": False}
    host.calls.clear()
    assert _lose(repair, host, 56.0, 200) == [
        (4, "up"),
        (14, "up"),
        (34, "up"),
        (74, "up"),
        (154, "up"),
    ], "five seconds after the restart, then at twice the distance each time"
    host.up_works = True
    assert [call for _, call in _lose(repair, host, 370.0, 60)] == ["up"], "and then no more"


@pytest.mark.parametrize("state", [{"available": False, "autostart": False}, None])
def test_an_owed_up_waits_for_the_link_and_the_configuration(state):
    repair, host = _known_leg()
    host.up_works = False
    _lose(repair, host, 10.0, 45)
    host.calls.clear()
    host.state = state
    assert _lose(repair, host, 56.0, 600) == []
    host.state = {"available": True, "autostart": False}
    assert [call for _, call in _lose(repair, host, 657.0, 300)][:1] == ["up"]


def test_a_leg_that_answers_again_owes_nothing():
    repair, host = _known_leg()
    host.up_works = False
    _lose(repair, host, 10.0, 45)
    host.calls.clear()
    assert _lose(repair, host, 56.0, 100, answering=True) == []


DUMP = {
    "interface": [
        {"interface": "lan", "device": "br-lan", "available": True, "autostart": True},
        {"interface": "wwan", "l3_device": "wlan0", "available": True, "autostart": True},
    ]
}


def test_netifd_is_asked_by_its_own_name(monkeypatch):
    ran = []

    def run(argv, **_):
        ran.append(argv[2:])
        failed = argv[-1] == "up"
        return subprocess.CompletedProcess(argv, int(failed), json.dumps(DUMP), "")

    monkeypatch.setattr(net, "run", run)
    monkeypatch.setattr(net, "run_or_dry", run)
    assert net.netifd_status("wwan")["autostart"] is True
    assert net.netifd_status("wan") is None
    ran.clear()
    assert net.netifd_restart("wwan") is False, "the up was refused"
    assert ran == [["network.interface.wwan", "down"], ["network.interface.wwan", "up"]]


def _agent(tmp_path, monkeypatch, **policy):
    agent = BondAgent(
        parse_config(
            {
                "agent": {"state_dir": str(tmp_path), "run_dir": str(tmp_path)},
                "home": {"endpoint": "home.example", "server_public_key": "k"},
                "policy": {"datapath": "packet", **policy},
                "paths": [
                    {"name": "sky", "interface": "wlan0"},
                    {"name": "phone", "interface": "br-lan", "relay_endpoint": "192.0.2.9:5000"},
                    {"name": "off", "interface": "eth0", "enabled": False},
                ],
            }
        )
    )
    seen = []
    monkeypatch.setattr(agent._uplink_repair, "settled", lambda *_, **__: False)
    monkeypatch.setattr(
        agent._uplink_repair,
        "check",
        lambda name, iface, **facts: seen.append((name, iface, facts)),
    )
    return agent, seen


def test_the_agent_offers_only_its_own_enabled_uplinks(tmp_path, monkeypatch):
    agent, seen = _agent(tmp_path, monkeypatch)
    monkeypatch.setattr(net, "wan_gateways", lambda: {"wlan0": "192.0.2.1"})
    agent.paths[0].interface = "wlan0"
    agent.repair_uplinks()
    agent.finish_uplink_repair(5)
    agent.paths[0].interface = None
    agent.repair_uplinks()
    agent.finish_uplink_repair(5)
    assert [(name, iface, facts["has_route"]) for name, iface, facts in seen] == [
        ("sky", "wlan0", True),
        ("sky", None, False),
    ]


@pytest.mark.parametrize(("mode", "order"), [("packet", ["repair", "tunnel"]), ("route", [])])
def test_only_packet_mode_runs_it_on_every_pass(tmp_path, monkeypatch, mode, order):
    """Route mode has its own repair."""
    agent, _ = _agent(tmp_path, monkeypatch, datapath=mode)
    ran = []
    monkeypatch.setattr(agent, "repair_uplinks", lambda: ran.append("repair"))
    monkeypatch.setattr(agent, "_ensure_packet_tunnel", lambda: ran.append("tunnel"))
    monkeypatch.setattr(agent, "_route_endpoint_host", lambda: "192.0.2.1")
    monkeypatch.setattr(agent, "_ensure_path_tunnel", lambda *_: None)
    agent.ensure_tunnels()
    assert ran == order


def test_one_failed_repair_does_not_end_the_pass(tmp_path, monkeypatch, caplog):
    agent, _ = _agent(tmp_path, monkeypatch)
    monkeypatch.setattr(net, "wan_gateways", dict)

    def fail(*_, **__):
        raise net.NetError("no answer in time")

    monkeypatch.setattr(agent._uplink_repair, "check", fail)
    for _ in range(2):
        agent.repair_uplinks()
        agent.finish_uplink_repair(5)
    assert caplog.text.count("no answer in time") == 2, "the next pass tries again"


def test_a_stuck_repair_does_not_hold_the_pass_and_is_not_started_twice(tmp_path, monkeypatch):
    """The pass is what hands a dying link over, so it may not wait for a command."""
    agent, _ = _agent(tmp_path, monkeypatch)
    monkeypatch.setattr(net, "wan_gateways", dict)
    stuck, started = threading.Event(), []

    def hang(name, *_, **__):
        started.append(name)
        stuck.wait(10)

    monkeypatch.setattr(agent._uplink_repair, "check", hang)
    begun = time.monotonic()
    for _ in range(3):
        agent.repair_uplinks()
    assert time.monotonic() - begun < 1
    assert not agent.finish_uplink_repair(0.05)
    assert started == ["sky"]
    stuck.set()
    assert agent.finish_uplink_repair(5)


def test_a_well_uplink_costs_no_thread(tmp_path, monkeypatch):
    agent, _ = _agent(tmp_path, monkeypatch)
    agent._uplink_repair = UplinkRepair(FakeNetifd())
    monkeypatch.setattr(net, "wan_gateways", lambda: {"wlan0": "192.0.2.1"})
    agent.paths[0].interface = "wlan0"
    agent.repair_uplinks()
    assert agent.finish_uplink_repair(5)
    first = agent._repair_thread
    agent.repair_uplinks()
    assert agent._repair_thread is first


def test_a_stopping_agent_lets_a_restart_finish(tmp_path, monkeypatch):
    """Ended between down and up, the interface would stay down, and the next agent
    never saw it with a route."""
    agent, _ = _agent(tmp_path, monkeypatch)
    waited = []
    monkeypatch.setattr(agent, "finish_uplink_repair", waited.append)
    for quiet in ("prepare_dirs", "start_dashboard", "start_transport", "loop_once"):
        monkeypatch.setattr(agent, quiet, lambda: None)
    monkeypatch.setattr(net, "ensure_sysctl", lambda: None)
    agent.run(once=True)
    assert len(waited) == 1


def test_a_restart_cut_short_still_owes_the_up(monkeypatch):
    repair, host = _known_leg()

    def cut_short(_logical):
        raise net.NetError("no answer in time")

    monkeypatch.setattr(host, "restart", cut_short)
    with pytest.raises(net.NetError):
        _lose(repair, host, 10.0, 45)
    host.calls.clear()
    assert _lose(repair, host, 56.0, 5) == [(4, "up")]
