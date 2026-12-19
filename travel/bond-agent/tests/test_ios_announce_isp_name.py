"""The router exposes the provider name an iOS companion announces (#359).

The iOS companion (`LegAnnouncer.swift`) renews its lease every 15 seconds with
a JSON body of exactly these keys, plus `isp_name` when its cellular resolver
has a name for the phone's public IP. These tests post that body over a real
socket to the real console handler and read the name back from the agent's
path, which is what the status page and dashboard show. They pin the receiving
contract from #172 to the sending side, so a rename on either end fails here
rather than silently leaving every iOS leg unnamed.
"""

from __future__ import annotations

import json
import urllib.error
import urllib.request

import pytest

from zippie.agent import BondAgent
from zippie.config import parse_config

PHONE = "10.99.0.151"  # leak-guard-allow


def _agent(tmp_path):
    return BondAgent(
        parse_config(
            {
                "agent": {
                    "private_key": "cGtleQ==",
                    "state_dir": str(tmp_path),
                    "run_dir": str(tmp_path / "run"),
                    "dashboard_host": "127.0.0.1",
                    "dashboard_port": 0,
                },
                "home": {
                    "endpoint": "home.example:51900",
                    "server_public_key": "c2VydmVy",
                    "address_cidr": "192.0.2.10/24",
                    "ports": [51900],
                },
                "policy": {"datapath": "packet", "transport_port": 51830, "mode": "aggregate"},
                "paths": [{"name": "ethernet", "interface": "eth0", "tier": 1}],
            }
        )
    )


@pytest.fixture
def served(tmp_path):
    agent = _agent(tmp_path)
    agent.start_dashboard()
    yield agent, f"http://127.0.0.1:{agent._http.server_address[1]}"
    agent._http.shutdown()


def _ios_announce_body(**extra):
    """The body `LegAnnouncer.announce` builds, key for key."""
    body = {
        "name": "operator-iphone",
        "host": PHONE,
        "port": 51999,
        "label": "iPhone (Verizon)",
        "lease_s": 45,
    }
    body.update(extra)
    return body


def _announce(base, token, body):
    # S310: `base` is the loopback server built by the fixture above.
    req = urllib.request.Request(  # noqa: S310
        base + "/api/legs/announce",
        data=json.dumps(body).encode(),
        method="POST",
        headers={"Content-Type": "application/json", "Authorization": f"Bearer {token}"},
    )
    try:
        with urllib.request.urlopen(req, timeout=5) as response:  # noqa: S310
            return response.status
    except urllib.error.HTTPError as error:
        return error.code


def _leg(agent):
    agent.reconcile_dynamic_legs()
    return next((p for p in agent.paths if p.name == "operator-iphone"), None)


def test_an_announced_ios_relay_exposes_its_isp_name(served):
    agent, base = served
    body = _ios_announce_body(isp_name="Example-Broadband")
    status = _announce(base, agent.console_token(), body)

    assert status == 200
    leg = _leg(agent)
    assert leg is not None
    assert leg.isp_name == "Example-Broadband"
    names = {p["name"]: p.get("isp_name") for p in agent.status_dict()["paths"]}
    assert names["operator-iphone"] == "Example-Broadband"


def test_a_renewal_without_a_name_clears_it(served):
    """The phone omits the key when its lookup failed or its IP changed, and the
    router must stop showing the old provider rather than keep it."""
    agent, base = served
    token = agent.console_token()
    assert _announce(base, token, _ios_announce_body(isp_name="Example-Broadband")) == 200
    assert _leg(agent).isp_name == "Example-Broadband"

    assert _announce(base, token, _ios_announce_body()) == 200
    assert _leg(agent).isp_name is None


def test_a_renewal_with_a_new_name_replaces_the_old_one(served):
    agent, base = served
    token = agent.console_token()
    assert _announce(base, token, _ios_announce_body(isp_name="First")) == 200
    assert _leg(agent).isp_name == "First"
    assert _announce(base, token, _ios_announce_body(isp_name="Second Provider")) == 200
    assert _leg(agent).isp_name == "Second Provider"


@pytest.mark.parametrize("bad", ["a" * 65, "Réseau", "bad\x07name"])
def test_a_name_the_router_refuses_refuses_the_whole_announce(served, bad):
    """Why the phone drops such a name itself (`IspDns.normalizedName`): the
    router answers 400 and the lease is not renewed, so a bad label sent
    anyway would cost the leg."""
    agent, base = served
    assert _announce(base, agent.console_token(), _ios_announce_body(isp_name=bad)) == 400
    assert _leg(agent) is None


def test_the_longest_name_the_phone_sends_is_accepted(served):
    agent, base = served
    name = "A" * 64
    assert _announce(base, agent.console_token(), _ios_announce_body(isp_name=name)) == 200
    assert _leg(agent).isp_name == name
