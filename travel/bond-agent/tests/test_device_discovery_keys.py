"""Every paired device proves itself with its own key, under an id that stays (#470).

The discovery roster used to give every entry one key, derived from the console
bearer token, numbered by position in the list of announced legs. So one
leaked entry proved as every device, and "client 2" named a different phone
whenever a leg came or went. These pin the replacement: a secret per device,
issued once at pairing, a stored client id, and a roster that carries only the
one-way discovery key of each.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import stat
import urllib.error
import urllib.request

import pytest

from zippie.agent import BondAgent
from zippie.config import parse_config
from zippie.device_keys import DeviceKeys, DeviceKeyStoreError, peer_discovery_key
from zippie.pairing import PairingRequests

# The Go core's PeerDiscoveryKey of the 32 bytes 00..1f. The same vector is
# pinned in travel/datapath-go/zippie/discovery_test.go, so the two ends cannot
# drift apart without one of them going red.
GO_VECTOR_SECRET = bytes(range(32))
GO_VECTOR_DISCOVERY_KEY = "5f57bb08b8ea8919ae150f638984a0bc6f0a9e5bc850116ca74fdec403309ebd"

# Generic addresses in the repo's documented 10.99/16 test range: announce
# only accepts a private host.
PHONE_ONE = "10.99.0.2"  # leak-guard-allow
PHONE_TWO = "10.99.0.3"  # leak-guard-allow


def _secrets(*seeds):
    """A secret source that hands out 32 bytes of each seed in turn."""
    it = iter(seeds)
    return lambda n: bytes([next(it)]) * n


# ---- the store -------------------------------------------------------------


def test_the_discovery_key_is_the_go_derivation():
    assert peer_discovery_key(GO_VECTOR_SECRET).hex() == GO_VECTOR_DISCOVERY_KEY


def test_each_device_gets_its_own_secret_and_id(tmp_path):
    keys = DeviceKeys(tmp_path, secret_fn=_secrets(0x11, 0x22))
    one = keys.issue("pixel-7")
    two = keys.issue("iphone-15")
    assert one == {"client_id": 1, "key_hex": "11" * 32}
    assert two == {"client_id": 2, "key_hex": "22" * 32}


def test_the_roster_carries_discovery_keys_and_never_a_secret(tmp_path):
    keys = DeviceKeys(tmp_path, secret_fn=_secrets(0x11, 0x22))
    one = keys.issue("pixel-7")
    two = keys.issue("iphone-15")
    roster = keys.roster()
    assert roster == [
        {"client_id": 1, "key_hex": peer_discovery_key(bytes.fromhex(one["key_hex"])).hex()},
        {"client_id": 2, "key_hex": peer_discovery_key(bytes.fromhex(two["key_hex"])).hex()},
    ]
    assert roster[0]["key_hex"] != roster[1]["key_hex"], "one key proves as every device"
    served = json.dumps(roster)
    assert one["key_hex"] not in served and two["key_hex"] not in served


def test_client_ids_survive_a_restart_and_do_not_shift(tmp_path):
    first = DeviceKeys(tmp_path, secret_fn=_secrets(0x11, 0x22))
    first.issue("pixel-7")
    first.issue("iphone-15")
    before = first.roster()

    # A new process, the way the router comes back after a reboot.
    again = DeviceKeys(tmp_path, secret_fn=_secrets(0x33))
    assert again.roster() == before
    assert again.issue("tablet")["client_id"] == 3
    assert again.roster()[:2] == before, "adding a device moved the ids of the others"


def test_pairing_again_keeps_the_id_and_retires_the_old_secret(tmp_path):
    keys = DeviceKeys(tmp_path, secret_fn=_secrets(0x11, 0x22, 0x44))
    old = keys.issue("pixel-7")
    keys.issue("iphone-15")
    new = keys.issue("pixel-7")
    assert new["client_id"] == old["client_id"]
    assert new["key_hex"] != old["key_hex"]
    served = {e["key_hex"] for e in keys.roster()}
    assert peer_discovery_key(bytes.fromhex(new["key_hex"])).hex() in served
    assert peer_discovery_key(bytes.fromhex(old["key_hex"])).hex() not in served
    assert len(keys.roster()) == 2


def test_the_file_is_readable_by_its_owner_only(tmp_path):
    keys = DeviceKeys(tmp_path)
    keys.issue("pixel-7")
    assert stat.S_IMODE(os.stat(keys.path).st_mode) == 0o600


def test_real_secrets_are_random_and_full_length(tmp_path):
    keys = DeviceKeys(tmp_path)
    one = keys.issue("pixel-7")["key_hex"]
    two = keys.issue("iphone-15")["key_hex"]
    assert len(bytes.fromhex(one)) == 32
    assert one != two


@pytest.mark.parametrize(
    "content",
    [
        "{not json",
        json.dumps({"version": 99, "next_client_id": 1, "devices": {}}),
        json.dumps({"version": 1, "next_client_id": 1, "devices": {"a": {"client_id": 1}}}),
        json.dumps(
            {
                "version": 1,
                "next_client_id": 3,
                "devices": {
                    "a": {"client_id": 1, "secret_hex": "11" * 32},
                    "b": {"client_id": 1, "secret_hex": "22" * 32},
                },
            }
        ),
    ],
)
def test_a_damaged_file_is_never_overwritten(tmp_path, content):
    """Treating it as empty would let the next pairing drop every other
    device's secret. The roster trusts nobody instead."""
    keys = DeviceKeys(tmp_path)
    keys.path.write_text(content)
    with pytest.raises(DeviceKeyStoreError):
        keys.issue("pixel-7")
    assert keys.roster() == []
    assert keys.path.read_text() == content


# ---- the agent -------------------------------------------------------------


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
                "paths": [{"name": "att", "interface": "eth0", "tier": 1}],
            }
        )
    )


def _token_key(agent) -> str:
    """The shared key the old roster gave every entry."""
    token = agent.console_token().encode("utf-8")
    return hmac.new(token, b"zippie/peer-proof/v1", hashlib.sha256).hexdigest()


def test_the_roster_is_not_derived_from_the_console_token(tmp_path):
    agent = _agent(tmp_path)
    agent.dynamic.announce(name="pixel-7", host=PHONE_ONE, port=51831)
    agent.dynamic.announce(name="iphone-15", host=PHONE_TWO, port=51831)
    assert agent.discovery_roster() == [], "an announced leg is not a paired device"

    issued = agent.issue_device_key("pixel-7")
    roster = agent.discovery_roster()
    assert [e["client_id"] for e in roster] == [issued["client_id"]]
    assert all(e["key_hex"] != _token_key(agent) for e in roster)


def test_a_damaged_store_still_pairs_without_a_credential(tmp_path):
    agent = _agent(tmp_path)
    agent.device_keys.path.write_text("{not json")
    assert agent.issue_device_key("pixel-7") is None
    assert agent.discovery_roster() == []


# ---- over the console ------------------------------------------------------


@pytest.fixture
def served(tmp_path):
    agent = _agent(tmp_path)
    # Loopback is not this router's LAN; admit it so the handshake can run.
    agent.pairing = PairingRequests(host_ok=lambda _h: True)
    agent.start_dashboard()
    yield agent, f"http://127.0.0.1:{agent._http.server_address[1]}"
    agent._http.shutdown()


def _call(base, method, path, body=None, token=None):
    headers = {"Content-Type": "application/json"}
    if token is not None:
        headers["Authorization"] = f"Bearer {token}"
    data = None if body is None else json.dumps(body).encode()
    req = urllib.request.Request(base + path, data=data, method=method, headers=headers)  # noqa: S310
    # `base` is built by the fixture above as http://127.0.0.1:<port>.
    try:
        with urllib.request.urlopen(req, timeout=5) as r:  # noqa: S310
            return r.status, json.loads(r.read())
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read())


def _pair(agent, base, name):
    ask = {"name": name, "link": "ethernet"}
    _, body = _call(base, "POST", "/api/legs/pair", ask)
    code = body["code"]
    status, _ = _call(base, "POST", "/api/legs/pair/approve", {"code": code}, agent.console_token())
    assert status == 200
    status, body = _call(base, "POST", "/api/legs/pair", {**ask, "code": code})
    assert status == 200 and body["pairing"] == "approved"
    return body


def test_pairing_hands_back_the_phones_own_credential_once(served):
    agent, base = served
    body = _pair(agent, base, "pixel-7")
    device = body["device"]
    assert device["client_id"] == 1
    assert len(bytes.fromhex(device["key_hex"])) == 32
    assert body["token"] == agent.console_token(), "pairing still grants write authority"

    status, roster = _call(base, "GET", "/api/discovery/roster", token=agent.console_token())
    assert status == 200
    assert roster == [
        {"client_id": 1, "key_hex": peer_discovery_key(bytes.fromhex(device["key_hex"])).hex()}
    ]


def test_two_phones_get_two_keys_and_neither_secret_is_served(served):
    agent, base = served
    one = _pair(agent, base, "pixel-7")["device"]
    two = _pair(agent, base, "iphone-15")["device"]
    assert one["client_id"] != two["client_id"]
    assert one["key_hex"] != two["key_hex"]

    _, roster = _call(base, "GET", "/api/discovery/roster", token=agent.console_token())
    assert {e["client_id"] for e in roster} == {one["client_id"], two["client_id"]}
    assert len({e["key_hex"] for e in roster}) == 2
    served_text = json.dumps(roster)
    assert one["key_hex"] not in served_text and two["key_hex"] not in served_text
