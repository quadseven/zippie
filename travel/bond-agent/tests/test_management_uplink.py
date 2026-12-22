"""What the kernel is asked to route, using a simulated physical uplink."""

from __future__ import annotations

import subprocess

import pytest

from zippie import net


@pytest.fixture
def host(monkeypatch):
    commands = []
    routes = [
        {"dev": "pbz0", "metric": 1},
        {"dev": "br-lan", "gateway": "192.0.2.17", "metric": 2},
        {"dev": "wan1", "gateway": "192.0.2.1", "metric": 10},
        {"dev": "wan2", "gateway": "198.51.100.1", "metric": 20},
    ]

    def execute(argv, **kwargs):
        commands.append(argv)
        return subprocess.CompletedProcess(argv, 0, stdout="[]", stderr="")

    monkeypatch.setattr(net, "default_routes", lambda: routes)
    monkeypatch.setattr(net, "run_or_dry", execute)
    monkeypatch.setattr(net, "run", execute)
    return commands, routes


def test_management_uses_the_current_physical_uplink(host):
    commands, routes = host
    net.sync_management_route(("wan1", "wan2"))
    assert [
        "ip",
        "-4",
        "route",
        "replace",
        "default",
        "via",
        "192.0.2.1",
        "dev",
        "wan1",
        "table",
        "16801",
        "proto",
        "242",
        "metric",
        "1",
    ] in commands
    assert commands[-1] == [
        "ip",
        "-4",
        "rule",
        "add",
        "priority",
        "0",
        "protocol",
        "242",
        "iif",
        "lo",
        "fwmark",
        "0x80000/0xff0000",
        "lookup",
        "16801",
    ]
    commands.clear()
    routes[2]["flags"] = ["linkdown"]
    net.sync_management_route(("wan1", "wan2"))
    assert [
        "ip",
        "-4",
        "route",
        "replace",
        "default",
        "via",
        "198.51.100.1",
        "dev",
        "wan2",
        "table",
        "16801",
        "proto",
        "242",
        "metric",
        "1",
    ] in commands
    assert all("pbz0" not in command and "br-lan" not in command for command in commands)


def test_management_rejects_non_uplinks(host, monkeypatch):
    commands, routes = host
    net.sync_management_route(())
    assert not commands
    monkeypatch.setattr(net, "default_routes", lambda: None)
    net.sync_management_route(("wan1",))
    assert not commands
    routes[:] = [
        {"dev": dev, "gateway": "192.0.2.7"} for dev in ("lo", "pbz0", "br-lan", "tun0")
    ] + [{"dev": "wan1", "gateway": "invalid"}, {"dev": "wan1", "gateway": "::1"}]
    monkeypatch.setattr(net, "default_routes", lambda: routes)
    net.sync_management_route(("lo", "pbz0", "br-lan", "tun0", "wan1"))
    assert not any("via" in argv for argv in commands)
    assert any("unreachable" in argv for argv in commands)
    assert any("0x80000/0xff0000" in argv for argv in commands)


@pytest.mark.parametrize("tagged", [False, True])
def test_rule_is_idempotent_and_foreign_tables_are_untouched(host, monkeypatch, tagged):
    import json

    commands, _ = host
    rules = [
        {"priority": 5210, "fwmark": "0x80000", "fwmask": "0xff0000", "table": "main"},
        {
            "priority": 0,
            "fwmark": "0x80000",
            "fwmask": "0xff0000",
            "iif": "lo",
            "table": "16801",
            "protocol": 242,
        },
    ]
    if not tagged:
        rules[1].pop("protocol")
    other = []

    def read(argv, **kwargs):
        rows = rules if "rule" in argv else other
        return subprocess.CompletedProcess(argv, 0, stdout=json.dumps(rows), stderr="")

    monkeypatch.setattr(net, "run", read)
    net.sync_management_route(("wan1",))
    assert not any("rule" in command for command in commands)
    commands.clear()
    other.append({"table": 16801, "dst": "default", "dev": "other", "protocol": "static"})
    with pytest.raises(net.NetError, match="in use"):
        net.sync_management_route(("wan1",))
    assert commands == []


def test_router_policy_refreshes_gateway_before_the_bond(tmp_path, host, monkeypatch):
    from pathlib import Path

    from zippie.agent import BondAgent
    from zippie.config import load_toml, parse_config

    commands, routes = host
    data = load_toml(Path(__file__).parents[2] / "gl-mt3000" / "zippie.toml")
    data["agent"].update(state_dir=str(tmp_path), run_dir=str(tmp_path / "run"))
    cfg = parse_config(data)
    assert cfg.management_uplinks == ("eth0", "apclix0", "apcli0")
    routes[2]["dev"] = "eth0"
    agent = BondAgent(cfg)
    monkeypatch.setattr(net, "ip_route_replace_multipath", lambda hops: commands.append(["bond"]))
    monkeypatch.setattr(agent._resolver, "kick", lambda *_: False)
    agent._install_default_route([("pbz0", 1)])
    assert commands[-1] == ["bond"]
    assert any("eth0" in cmd for cmd in commands[:-1])
    commands.clear()
    agent._install_default_route([("pbz0", 1)])
    assert not commands
    routes[2]["gateway"] = "198.51.100.25"
    agent._install_default_route([("pbz0", 1)])
    assert any("198.51.100.25" in cmd for cmd in commands)
    assert ["bond"] not in commands


def test_removal_only_deletes_the_owned_routes_and_rule(host, monkeypatch):
    import json

    commands, _ = host
    rules = [
        {"priority": 5210, "fwmark": "0x80000", "fwmask": "0xff0000", "table": "main"},
        {
            "priority": 0,
            "fwmark": "0x80000",
            "fwmask": "0xff0000",
            "iif": "lo",
            "table": "16801",
            "protocol": 242,
        },
    ]
    rules[1].pop("protocol")
    routes = [{"table": 16801, "dst": "default", "metric": n, "protocol": 242} for n in (1, 32767)]

    def read(argv, **kwargs):
        return subprocess.CompletedProcess(
            argv, 0, stdout=json.dumps(rules if "rule" in argv else routes), stderr=""
        )

    monkeypatch.setattr(net, "run", read)
    net.clear_management_route()
    assert len(commands) == 3
    assert commands[0][2:4] == ["rule", "del"]
    assert all("16801" in cmd and "242" in cmd and "main" not in cmd for cmd in commands)


@pytest.mark.parametrize("bad", ["wan1", ["lo"], ["pbz0"], ["br-lan"], ["tun0"], [9]])
def test_configuration_rejects_non_physical_names(bad):
    from zippie.config import parse_config

    with pytest.raises(ValueError, match="management_uplinks"):
        parse_config(
            {
                "home": {"endpoint": "home.example.com"},
                "paths": [],
                "agent": {"management_uplinks": bad},
            }
        )
