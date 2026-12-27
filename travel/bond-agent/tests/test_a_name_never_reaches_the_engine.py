"""A name that does not resolve must not hold up the links that need none (#844)."""

from __future__ import annotations

import dataclasses

import pytest
from go_engine import go_binary, socket_path  # noqa: F401
from test_datapath_contract import attach, far, wait_for  # noqa: F401
from test_go_datapath_supervisor import start  # noqa: F401
from test_reconcile_link import _make_agent

from zippie import agent as agent_module
from zippie import net
from zippie.models import PathRuntime, PathState
from zippie.transport import LinkEndpoint


@pytest.fixture
def bond(start, tmp_path, monkeypatch):  # noqa: F811
    """An agent with a real Go engine and one leg through home, whose name never resolves."""
    lookups = []

    def never(host, **_):
        lookups.append(host)
        raise TimeoutError(host)

    monkeypatch.setattr(net, "resolve_host", never)
    agent = _make_agent(tmp_path, interface="lo")
    agent.lookups = lookups
    agent._home_ip = None
    agent._transport = start()
    wait_for("the engine", lambda: agent._transport._up)
    return agent


def _add_relay(agent, address):
    """A phone's leg: it dials a plain address of its own and needs no name."""
    config = dataclasses.replace(agent.paths[0].config, name="phone")
    phone = PathRuntime("phone", config)
    phone.config.relay_endpoint = f"{address[0]}:{address[1]}"
    phone.interface, phone.state, phone.effective_weight = "lo", PathState.UP, 100
    agent.paths.append(phone)


def _legs(agent):
    return {
        p.name for p in agent.paths if agent._transport_ids.get(p.name) in agent._transport_links
    }


def test_a_plain_address_is_added_while_home_has_none(bond, far):  # noqa: F811
    _add_relay(bond, far.address)
    bond.sync_transport()
    assert bond.lookups, "home was looked up"
    assert _legs(bond) == {"phone"}
    assert bond._transport.stats_dict()["links"] == 1


def test_a_link_stays_when_home_no_longer_resolves(bond, monkeypatch):
    bond._home_ip = "127.0.0.1"
    bond.sync_transport()
    assert _legs(bond) == {"wifi"}
    monkeypatch.setattr(agent_module, "_HOME_IP_TTL_S", 0.0)
    bond.sync_transport()
    assert bond.lookups, "the address was too old, so home was looked up again"
    assert _legs(bond) == {"wifi"}
    assert bond._transport.stats_dict()["links"] == 1


def test_the_status_says_how_long_the_links_differ(bond, monkeypatch):
    clock = [100.0]
    monkeypatch.setattr(agent_module.time, "monotonic", lambda: clock[0])
    bond.sync_transport()
    clock[0] = 107.0
    bond.sync_transport()
    assert bond.status_dict()["links_behind_s"] == 7.0
    bond._home_ip = "127.0.0.1"
    bond.sync_transport()
    assert bond.status_dict()["links_behind_s"] is None


def test_a_refused_list_counts_as_not_applied(bond, monkeypatch):
    bond._home_ip = "127.0.0.1"
    bond.sync_transport()
    assert bond._transport.links_applied
    # The engine refuses a negative weight, and with it the whole list.
    bond._transport._links[bond._transport_ids["wifi"]]["max_kbps"] = -1
    bond.sync_transport()
    assert not bond._transport.links_applied
    assert bond.status_dict()["links_behind_s"] is not None


def test_a_reserve_without_an_address_waits_outside_the_engine(bond):
    engine = bond._transport
    engine.set_reserves([LinkEndpoint(7, "reserve", None, ("home.example", 51902))])
    assert not engine.links_applied
    engine.set_reserves([LinkEndpoint(7, "reserve", None, ("127.0.0.1", 51902))])
    assert engine.links_applied
