"""A phone's goodbye may say why it left, and only a known reason is believed (zippie#522)."""

import re
from pathlib import Path

import pytest
from zippie.dynamic import (
    DEFAULT_LEASE_S,
    WITHDRAWN_REASON_MAX,
    WITHDRAW_REASONS,
    DynamicLegs,
    withdraw_reason,
)


# The words the phone app may send (#777).
KNOWN = [
    "off_by_choice",
    "user_stop",
    "self_check",
    "service_stopped",
    "network_lost",
    "data_cap",
]

# The two words #651 names. The router accepts them before any app sends them: the
# phone side builds on #643 and is out of scope there, so the app's own list stands.
AHEAD_OF_THE_APP = [
    "cellular_unbound",
    "budget_exhausted",
]

# A made-up phone address on the router's LAN, as in test_console_seam.py.
PHONE_HOST = "10.99.0.2"  # leak-guard-allow


@pytest.mark.parametrize("reason", KNOWN)
def test_a_known_reason_passes_through(reason):
    assert withdraw_reason(reason) == reason


@pytest.mark.parametrize("reason", AHEAD_OF_THE_APP)
def test_a_reason_the_ticket_names_passes_through(reason):
    assert withdraw_reason(reason) == reason


def test_anything_else_is_dropped_not_trusted():
    for value in ["", "OFF_BY_CHOICE", "off_by_choice ", "failed", None, 3, ["off_by_choice"]]:
        assert withdraw_reason(value) is None


def test_the_reasons_are_a_closed_list():
    assert WITHDRAW_REASONS == frozenset(KNOWN + AHEAD_OF_THE_APP)


def test_the_app_sends_no_reason_the_router_drops():
    app = Path(__file__).parents[3] / "companion-android/app/src/main/java/app/zippie/companion"
    sent = re.findall(
        r'const val WITHDRAW_(?!PATH)\w+ = "(\w+)"', (app / "LegAnnouncer.kt").read_text()
    )
    assert sorted(sent) == sorted(KNOWN)


class Clock:
    def __init__(self) -> None:
        self.t = 1000.0

    def __call__(self) -> float:
        return self.t


def test_a_reason_alone_creates_no_leg():
    """A phone that never announced may still say why it is quiet. Saying so makes
    no leg, no lease and no route, and a name that is no leg name is not kept."""
    d = DynamicLegs(clock=Clock())
    assert d.withdraw("phone", reason="cellular_unbound") is False
    assert d.live() == []
    assert d.remaining("phone") is None
    assert d.withdrawn() == [("phone", "cellular_unbound")]
    d.withdraw("Phone!", reason="cellular_unbound")
    assert d.withdrawn() == [("phone", "cellular_unbound")]


def test_an_unknown_reason_is_not_kept():
    d = DynamicLegs(clock=Clock())
    d.announce(name="phone", host=PHONE_HOST, port=51999)
    assert d.withdraw("phone", reason="failed_radio") is True
    assert d.withdrawn() == []


def test_a_withdraw_keeps_the_reason_for_one_lease():
    c = Clock()
    d = DynamicLegs(clock=c)
    d.announce(name="phone", host=PHONE_HOST, port=51999)
    assert d.withdraw("phone", reason="cellular_unbound") is True
    assert d.withdrawn() == [("phone", "cellular_unbound")]
    c.t += DEFAULT_LEASE_S - 1
    assert d.withdrawn() == [("phone", "cellular_unbound")]
    c.t += 2
    assert d.withdrawn() == []


def test_the_latest_reason_replaces_the_earlier_one():
    c = Clock()
    d = DynamicLegs(clock=c)
    d.withdraw("phone", reason="cellular_unbound")
    c.t += 15
    d.withdraw("phone", reason="budget_exhausted")
    assert d.withdrawn() == [("phone", "budget_exhausted")]
    # One lease from the LATEST goodbye, not from the first, whose lease is over by now.
    c.t += DEFAULT_LEASE_S - 14
    assert d.withdrawn() == [("phone", "budget_exhausted")]
    c.t += 15
    assert d.withdrawn() == []


def test_a_bare_withdraw_keeps_the_reason_the_phone_gave_before():
    d = DynamicLegs(clock=Clock())
    d.withdraw("phone", reason="cellular_unbound")
    d.withdraw("phone")
    assert d.withdrawn() == [("phone", "cellular_unbound")]


def test_the_kept_reasons_are_capped_in_count():
    d = DynamicLegs(clock=Clock())
    for i in range(WITHDRAWN_REASON_MAX + 5):
        d.withdraw(f"phone-{i}", reason="budget_exhausted")
    kept = d.withdrawn()
    assert len(kept) == WITHDRAWN_REASON_MAX
    assert kept[-1] == (f"phone-{WITHDRAWN_REASON_MAX + 4}", "budget_exhausted")
    assert ("phone-0", "budget_exhausted") not in kept


def test_the_next_announcement_clears_the_reason():
    d = DynamicLegs(clock=Clock())
    d.withdraw("phone", reason="cellular_unbound")
    d.announce(name="phone", host=PHONE_HOST, port=51999)
    assert d.withdrawn() == []


def test_a_goodbye_that_arrives_during_an_older_announce_keeps_its_reason(monkeypatch):
    """The announce reads the neighbour table outside the lock, so a goodbye can overtake it."""
    from zippie import dynamic

    legs = dynamic.DynamicLegs()

    def goodbye_meanwhile(_host):
        legs.withdraw("phone", reason="cellular_unbound")

    monkeypatch.setattr(dynamic, "lan_neighbor", goodbye_meanwhile)
    legs.announce(name="phone", host=PHONE_HOST, port=51999)
    assert legs.withdrawn() == [("phone", "cellular_unbound")]

    # The next announce is newer than the goodbye, so the reason is over.
    monkeypatch.setattr(dynamic, "lan_neighbor", lambda _host: None)
    legs.announce(name="phone", host=PHONE_HOST, port=51999)
    assert legs.withdrawn() == []


def test_a_goodbye_under_a_configured_legs_name_does_not_mark_that_leg(tmp_path, monkeypatch):
    from zippie import net
    from zippie.agent import BondAgent
    from zippie.config import (
        AgentConfig,
        Datapath,
        HomeConfig,
        PathConfig,
        PathMatch,
        PolicyConfig,
    )

    monkeypatch.setattr(net, "wan_gateways", lambda: {"eth0": "192.0.2.1"})
    monkeypatch.setattr(net, "wg_peer_endpoint", lambda _iface: None)
    wired = PathConfig(name="eth", tier=1, match=PathMatch(type="interface", interface="eth0"))
    agent = BondAgent(
        AgentConfig(
            home=HomeConfig(endpoint="home.example.com", server_public_key="SERVERKEY=="),
            policy=PolicyConfig(datapath=Datapath.PACKET),
            paths=[wired],
            state_dir=str(tmp_path / "state"),
            run_dir=str(tmp_path / "run"),
        )
    )
    agent.dynamic.withdraw("eth", reason="budget_exhausted")
    agent.dynamic.withdraw("phone", reason="cellular_unbound")

    doc = agent.status_dict()

    assert "withdraw_reason" not in next(p for p in doc["paths"] if p["name"] == "eth")
    assert doc["withdrawn_legs"] == [{"name": "phone", "reason": "cellular_unbound"}]
