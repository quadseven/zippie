"""Fleet membership survives report loss, including beyond the former day limit."""

import hub
import pytest


def path(name, **extra):
    row = dict(name=name, interface="wan", effective_weight=2, in_bond=True)
    return {**row, **extra}


# The old expiry boundary remains a regression case even though it is no
# longer a configuration knob. Only the last sample may expire.
DAY = 24 * 60 * 60


@pytest.fixture()
def reg():
    return hub.Registry([{"name": "travel-router"}])


@pytest.fixture()
def advance(monkeypatch):
    now = 100
    monkeypatch.setattr(hub.time, "time", lambda: now)

    def elapse(seconds):
        nonlocal now
        now += seconds

    return elapse


def _names(registry) -> set[str]:
    return {n["name"] for n in registry.snapshot()}


def test_a_client_past_the_retention_window_stays_in_the_fleet(reg, advance):
    reg.note_client("old-phone", {"paths": [path("wan")]})
    assert "old-phone" in _names(reg)
    advance(DAY + 60)
    assert "old-phone" in _names(reg)
    node = next(n for n in reg.snapshot() if n["name"] == "old-phone")
    assert node["state"] == "down"
    assert node["reason"] == "stopped reporting"
    assert node["lastSeen"] == hub._iso(100)
    assert node["legs"][0]["lastSeen"] == node["lastSeen"]


def test_eviction_is_permanent_not_just_hidden(reg, advance):
    """Evict bulky stale samples, keeping only the fleet identity and history."""
    reg.note_client("old-phone", {"paths": [path("wan")], "samples": [1, 2]})
    advance(DAY + 60)
    reg.snapshot()
    with reg._lock:
        assert reg._clients["old-phone"]["status"] is None
    assert "old-phone" in _names(reg)


def test_a_merely_stale_client_is_still_listed(reg, advance):
    reg.note_client("phone", {"name": "phone"})
    advance(hub.CLIENT_STALE_S * 2)
    assert "phone" in _names(reg), "a stale client was dropped instead of shown"


def test_staleness_changes_state_without_expiring_membership(reg, advance):
    reg.note_client("phone", {"paths": [path("a")]})
    advance(hub.CLIENT_STALE_S)
    assert reg.snapshot()[-1]["state"] == "reporting"
    advance(1)
    stale = reg.snapshot()[-1]
    assert stale["name"] == "phone"
    assert stale["state"] == "down"
    assert stale["carrying"] == 0


def test_a_client_just_inside_the_window_stays(reg, advance):
    reg.note_client("phone", {"name": "phone"})
    advance(DAY - 60)
    assert "phone" in _names(reg)


def test_reporting_again_renews_a_client(reg, advance):
    reg.note_client("phone", {"name": "phone"})
    advance(DAY - 60)
    reg.note_client("phone", {"name": "phone"})
    assert reg.snapshot()[-1]["lastSeen"] == hub._iso(100 + DAY - 60)
    advance(DAY - 60)
    assert "phone" in _names(reg), "a regularly-reporting client aged out"


def test_a_router_is_never_evicted(reg) -> None:
    """Routers come from config and are always listed, unreachable or not -
    "omitting the node would make a dead router look like a router nobody
    added". Eviction must not touch them however long they have been silent."""
    assert "travel-router" in _names(reg)
    for _ in range(3):
        assert "travel-router" in _names(reg)
    node = next(n for n in reg.snapshot() if n["name"] == "travel-router")
    assert node["unreachable"] is True, (
        "a router that has never answered must be listed AS unreachable"
    )


def test_evicting_one_client_leaves_the_others(reg, advance):
    reg.note_client("old", {"paths": [path("a")]})
    advance(DAY + 60)
    reg.note_client("current", {"paths": [path("a")]})
    names = _names(reg)
    assert "old" in names
    assert {"current", "travel-router"} <= names
    nodes = {n["name"]: n for n in reg.snapshot()}
    assert nodes["old"]["state"] == "down"
    assert nodes["current"]["carrying"] == 1
    assert nodes["current"]["state"] == "reporting"
    assert nodes["travel-router"]["unreachable"]


def test_first_client_report_has_complete_node_fields(advance):
    reg = hub.Registry([])
    assert reg.snapshot() == []
    assert reg.note_client("new", {"paths": []})
    (node,) = reg.snapshot()
    assert node["staleMs"] == 0
    assert node["lastSeen"] == hub._iso(100)
    assert node["state"] == "reporting"
    assert node["reason"] is None
    assert node["legs"] == []


def test_never_seen_and_omitted_legs_have_distinct_reasons(advance):
    reg = hub.Registry([{"name": "r", "expected_legs": ["spare"]}])
    (cold,) = reg.snapshot()
    assert cold["lastSeen"] is None and cold["staleMs"] is None
    assert cold["state"] == "down" and cold["reason"] == "not answering"
    assert cold["legs"][0]["last_error"] == "awaiting first report"
    reg.note_router("r", {"paths": [path("a")]})
    advance(5)
    reg.note_router("r", {"paths": []})
    (node,) = reg.snapshot()
    assert node["state"] == "reporting" and node["reason"] is None
    assert node["staleMs"] == 0 and node["lastSeen"] == hub._iso(105)
    legs = {p["name"]: p for p in node["legs"]}
    assert legs["spare"]["lastSeen"] is None
    assert legs["spare"]["last_error"] == "awaiting first report"
    assert legs["a"]["lastSeen"] == hub._iso(100)
    assert legs["a"]["last_error"] == "absent from report"


def test_partial_failure_and_recovery(monkeypatch):
    monkeypatch.setattr(hub.time, "time", lambda: 100)
    reg = hub.Registry([{"name": "r"}])
    reg.note_router("r", {"paths": [path("a"), path("b", last_error="no signal")]})
    monkeypatch.setattr(hub.time, "time", lambda: 105)
    reg.note_router("r", {"paths": [path("a")]})
    (node,) = reg.snapshot()
    assert node["carrying"] == 1
    missing = node["legs"][1]
    assert missing["state"] == "down" and missing["lastSeen"] == hub._iso(100)
    assert missing["last_error"] == "no signal"
    reg.note_router("r", None)
    (node,) = reg.snapshot()
    assert node["lastSeen"] == hub._iso(105)
    assert node["state"] == "down" and node["carrying"] == 0
    assert [leg["state"] for leg in node["legs"]] == ["down", "down"]
    reg.note_router("r", {"paths": [path("b"), path("a")]})
    (node,) = reg.snapshot()
    assert node["carrying"] == 2 and len(node["legs"]) == 2
    assert not any(leg.get("missing") for leg in node["legs"])


def test_client_silence_and_return(monkeypatch):
    reg = hub.Registry([])
    monkeypatch.setattr(hub.time, "time", lambda: 100)
    reg.note_client("c", {"paths": [path("a")]})
    monkeypatch.setattr(hub.time, "time", lambda: 100000)
    (node,) = reg.snapshot()
    assert node["unreachable"] and node["carrying"] == 0
    assert node["legs"][0]["state"] == "down"
    assert reg.note_client("c", {"paths": [path("a")]})
    assert reg.snapshot()[0]["carrying"] == 1


def test_deployed_roster(monkeypatch, deployed_routers):
    routers = deployed_routers
    reg = hub.Registry(routers)
    (node,) = reg.snapshot()
    assert len(node["legs"]) == 6
    assert all(p["state"] == "down" and p["lastSeen"] is None for p in node["legs"])
    reg.note_router(
        node["name"], {"paths": [path("iphone-demo", relay_endpoint="relay")]}
    )
    assert len(reg.snapshot()[0]["legs"]) == 6
    assert {
        p["name"]
        for p in reg.snapshot()[0]["legs"]
        if p.get("missing") and p["name"].startswith("pixel")
    } == {"pixel-1", "pixel-2"}
    monkeypatch.setenv("HUB_RELAY_NAMES", "mobile,backup,spare")
    reg = hub.Registry(routers)
    assert {p["name"] for p in reg.snapshot()[0]["legs"]} == {
        "ethernet",
        "hotspot",
        "hotspot-2ghz",
        "mobile",
        "backup",
        "spare",
    }


def _legs(reg):
    return {p["name"]: p for p in reg.snapshot()[0]["legs"]}


def test_a_path_never_seen_is_marked_and_one_that_left_is_not(advance):
    reg = hub.Registry(
        [{"name": "r", "expected_legs": ["spare"], "relay_slots": ["phone-1"]}]
    )
    assert all(leg["never_seen"] for leg in _legs(reg).values())
    reg.note_router("r", {"paths": [path("spare"), path("main")]})
    advance(5)
    reg.note_router("r", {"paths": [path("main")]})
    legs = _legs(reg)
    assert legs["spare"]["missing"] and legs["spare"]["state"] == "down"
    assert not legs["spare"].get("never_seen"), "it carried and went away: that is news"
    assert legs["phone-1"]["never_seen"]
    assert not legs["main"].get("never_seen")


@pytest.mark.parametrize(
    "told",
    [
        {"withdrawn_legs": [{"name": "phone-1", "reason": "network_lost"}]},
        {"withdrawn_legs": [{"name": "phone-1", "reason": "user_stop"}]},
    ],
)
def test_a_phone_that_told_us_something_is_not_never_seen(told):
    reg = hub.Registry([{"name": "r", "relay_slots": ["phone-1"]}])
    reg.note_router("r", {"paths": [path("main")], **told})
    leg = _legs(reg)["phone-1"]
    assert leg["missing"] and not leg.get("never_seen")


def test_a_declared_relay_nobody_has_seen_is_never_seen():
    reg = hub.Registry([{"name": "r", "leg_names": {"phone-1": "Android phone"}}])
    reg.note_router("r", {"paths": [path("main")], "declared_relays": ["phone-1"]})
    leg = _legs(reg)["phone-1"]
    assert leg["never_seen"] and leg["label"] == "Android phone"


def radio(name, ssid="Upstream one", **extra):
    """A repeater leg as the router reports it: only a station radio has an SSID."""
    return path(name, ssid=ssid, **extra)


def _moved_network(advance, *after):
    """The repeater carried on one radio, then `after` is all the router lists."""
    reg = hub.Registry([{"name": "r", "expected_legs": ["radio-5", "radio-2"]}])
    reg.note_router("r", {"paths": [radio("radio-5")]})
    advance(5)
    reg.note_router("r", {"paths": list(after)})
    return reg


# The expected values below are the rule the operator's order gives: a repeater
# leg that is gone while the repeater carries elsewhere is a network that was
# left. It is no fault, and it is off the page after a day.
def test_a_network_the_repeater_left_is_not_a_fault(advance):
    reg = _moved_network(advance, radio("radio-2", "Upstream two"))
    leg = _legs(reg)["radio-5"]
    assert leg["left_network"] is True and leg["missing"] is True
    assert leg["state"] == "absent" and leg["last_error"] is None
    assert leg["lastSeen"] == hub._iso(100)
    assert not leg.get("never_seen")
    assert reg.snapshot()[0]["carrying"] == 1


def test_a_slot_the_router_lists_without_an_interface_is_a_left_network(advance):
    """The router keeps every configured slot in its report, empty ones too."""
    empty = {"name": "radio-5", "interface": None, "ssid": None, "state": "down"}
    reg = _moved_network(advance, empty, radio("radio-2", "Upstream two"))
    assert _legs(reg)["radio-5"]["left_network"] is True


def test_a_left_network_is_gone_after_a_day_and_not_before(advance):
    reg = _moved_network(advance, radio("radio-2", "Upstream two"))
    advance(DAY - 5)  # exactly one day after it was last seen
    assert "radio-5" in _legs(reg)
    advance(1)
    assert "radio-5" not in _legs(reg)


@pytest.mark.parametrize(
    "after",
    [
        [],
        [radio("radio-2", "Upstream two", in_bond=False)],
        [dict(radio("radio-2", "Upstream two"), effective_weight=0)],
        [path("cable")],
        [path("phone", relay_endpoint="relay", ssid="Upstream two")],
    ],
    ids=["nothing", "out-of-bond", "no-weight", "cable", "phone"],
)
def test_a_repeater_leg_stays_down_while_no_other_repeater_leg_carries(advance, after):
    leg = _legs(_moved_network(advance, *after))["radio-5"]
    assert not leg.get("left_network") and leg["state"] == "down"


def test_a_cable_that_went_away_stays_down(advance):
    reg = hub.Registry([{"name": "r"}])
    reg.note_router("r", {"paths": [path("cable"), radio("radio-2")]})
    advance(5)
    reg.note_router("r", {"paths": [radio("radio-2")]})
    leg = _legs(reg)["cable"]
    assert not leg.get("left_network") and leg["state"] == "down"


def test_a_left_network_stays_left_when_the_next_one_fails(advance):
    reg = _moved_network(advance, radio("radio-2", "Upstream two"))
    advance(5)
    reg.note_router("r", {"paths": []})
    legs = _legs(reg)
    assert legs["radio-5"]["left_network"] is True
    assert legs["radio-2"]["state"] == "down", "the one in use is the fault"
    reg.note_router("r", None)
    assert _legs(reg)["radio-5"]["left_network"] is True


def test_a_network_that_is_joined_again_starts_over(advance):
    reg = _moved_network(advance, radio("radio-2", "Upstream two"))
    advance(DAY * 2)
    reg.note_router("r", {"paths": [radio("radio-5")]})
    assert not _legs(reg)["radio-5"].get("missing")
    advance(5)
    reg.note_router("r", {"paths": []})
    leg = _legs(reg)["radio-5"]
    assert not leg.get("left_network") and leg["state"] == "down"


def test_a_phones_own_report_never_makes_a_left_network(advance):
    reg = hub.Registry([])
    reg.note_client("c", {"paths": [radio("wifi")]})
    advance(5)
    reg.note_client("c", {"paths": [radio("wifi-2", "Upstream two")]})
    leg = _legs(reg)["wifi"]
    assert not leg.get("left_network") and leg["state"] == "down"


def test_the_routers_own_name_wins_and_the_plain_name_fills_the_gap(monkeypatch):
    monkeypatch.setenv("HUB_RELAY_NAMES", "private-pin")
    names = {"wan": "Ethernet", "radio": "Second Wi-Fi", "phone-1": "Android phone"}
    reg = hub.Registry(
        [
            {
                "name": "r",
                "expected_legs": ["wan", "radio"],
                "relay_slots": ["phone-1"],
                "leg_names": names,
            }
        ]
    )
    assert _legs(reg)["private-pin"]["label"] == "Android phone", (
        "a pin never shows its private name"
    )
    reg.note_router(
        "r", {"paths": [path("wan", label="Wi-Fi: Cafe"), path("radio", label="radio")]}
    )
    legs = _legs(reg)
    assert legs["wan"]["label"] == "Wi-Fi: Cafe", (
        "the app shows this word, so the page does too"
    )
    assert legs["radio"]["label"] == "Second Wi-Fi"
    reg.note_router("r", {"paths": []})
    assert _legs(reg)["wan"]["label"] == "Wi-Fi: Cafe"
    assert _legs(reg)["radio"]["label"] == "Second Wi-Fi"


@pytest.mark.parametrize("names", [None, [], "x", {"spare": 7}, {"spare": ""}])
def test_bad_plain_names_never_stop_the_hub(names):
    reg = hub.Registry([{"name": "r", "expected_legs": ["spare"], "leg_names": names}])
    assert _legs(reg)["spare"].get("label", "spare") == "spare"


def test_every_deployed_path_has_a_plain_name(deployed_routers):
    (router,) = deployed_routers
    paths = router["expected_legs"] + router["relay_slots"]
    labels = [leg["label"] for leg in hub.Registry([router]).snapshot()[0]["legs"]]
    assert len(set(labels)) == len(paths) == len(labels)
    assert not set(labels) & set(paths)
    assert not any("-" in label.replace("Wi-Fi", "") for label in labels)


def test_withdrawal_survives_an_empty_report_and_clears_on_return():
    reg = hub.Registry([{"name": "r"}])
    leg = path("mobile", relay_endpoint="relay")
    reg.note_router("r", {"paths": [leg]})
    reg.note_router(
        "r", {"withdrawn_legs": [{"name": "mobile", "reason": "budget_exhausted"}]}
    )
    reg.note_router("r", {"paths": []})
    (missing,) = reg.snapshot()[0]["legs"]
    assert missing["last_error"] == "budget_exhausted"
    reg.note_router("r", {"paths": [leg]})
    assert "last_error" not in reg.snapshot()[0]["legs"][0]


def test_link_id_without_name_survives_interface_change():
    reg = hub.Registry([{"name": "r"}])
    for interface in ["a", "b"]:
        reg.note_router("r", {"paths": [{"link_id": 4, "interface": interface}]})
    reg.note_router("r", None)
    (leg,) = reg.snapshot()[0]["legs"]
    assert leg["name"] == "link-4"


def test_leg_capacity_refuses_churn_without_losing_history(monkeypatch):
    monkeypatch.setattr(hub, "CLIENT_LEG_MAX", 1)
    reg = hub.Registry([])
    assert reg.note_client("c", {"paths": [path("a")]})
    assert not reg.note_client("c", {"paths": [path("b")]})
    assert reg.note_client("c", {"paths": []})
    assert reg.snapshot()[0]["legs"][0]["name"] == "a"


def test_router_roster_does_not_consume_client_leg_capacity():
    reg = hub.Registry(
        [{"name": "r", "expected_legs": ["spare"], "relay_slots": ["relay"]}]
    )
    full = [path(f"wan-{i}") for i in range(hub.CLIENT_LEG_MAX)]
    # A refused first report cannot leave a client without history.
    assert not reg.note_client("c", {"paths": full + [path("extra")]})
    assert _names(reg) == {"r"}
    assert reg.note_client("c", {"paths": full})
    assert not reg.note_client("c", {"paths": [path("extra")]})
    assert reg.note_client("c", {"paths": [full[0]]})
    router, client = reg.snapshot()
    assert router["unreachable"] is True
    assert client["unreachable"] is False
    assert len(client["legs"]) == hub.CLIENT_LEG_MAX
    assert client["carrying"] == 1
    assert all(p["missing"] for p in client["legs"][1:])


def test_malformed_path_list_preserves_last_observation(advance):
    reg = hub.Registry([{"name": "r"}])
    reg.note_router("r", {"paths": [path("a")]})
    advance(5)
    for paths in (None, "invalid", [None, 12, {}, "invalid"]):
        reg.note_router("r", {"paths": paths})
        (node,) = reg.snapshot()
        (leg,) = node["legs"]
        assert leg["state"] == "down" and leg["lastSeen"] == hub._iso(100)
        assert node["carrying"] == 0


def test_returning_relay_reuses_its_slot_with_partial_pins(monkeypatch, advance):
    """DESIGN-hub.md, first example. Only primary has a pin."""
    # The blank second position and the omitted third one both stay available.
    monkeypatch.setenv("HUB_RELAY_NAMES", "fixed, ")
    reg = hub.Registry(
        [{"name": "r", "relay_slots": ["primary", "phone-1", "phone-2"]}]
    )
    (cold,) = reg.snapshot()
    assert {p["name"] for p in cold["legs"]} == {"fixed", "phone-1", "phone-2"}

    relay = path("phone-demo", relay_endpoint="relay")
    for _ in range(3):
        advance(5)
        reg.note_router("r", {"paths": [relay]})
        (live,) = reg.snapshot()
        assert live["carrying"] == 1
        assert len(live["legs"]) == 3
        assert {p["name"] for p in live["legs"] if p.get("missing")} == {
            "fixed",
            "phone-2",
        }
        advance(5)
        reg.note_router("r", {"paths": []})
        (quiet,) = reg.snapshot()
        assert len(quiet["legs"]) == 3
        (missing,) = [p for p in quiet["legs"] if p["name"] == "phone-demo"]
        assert missing["state"] == "down"
        assert missing["lastSeen"] == live["lastSeen"]


def test_down_reason_survives_all_router_poll_outcomes(reg):
    (cold,) = reg.snapshot()
    assert cold["reachable"] is False and cold["configError"] is None
    assert cold["reason"] == "not answering"
    reg.note_router("travel-router", None, reachable=True)
    (stopped,) = reg.snapshot()
    assert stopped["reason"] == "agent stopped"
    reg.note_router("travel-router", None, config_error="invalid address")
    (invalid,) = reg.snapshot()
    assert invalid["reason"] == "invalid address"
    assert invalid["lastSeen"] is None


def test_a_down_node_names_its_present_state_not_an_old_error(reg, advance):
    """A report may carry an error of its own at the top level. Once the node
    is down that error is history: the reason says what the hub sees now."""
    reg.note_router(
        "travel-router", {"paths": [path("a")], "last_error": "home unreachable"}
    )
    reg.note_router("travel-router", None)
    (router,) = reg.snapshot()
    assert router["state"] == "down"
    assert router["reason"] == "not answering"

    reg.note_client("phone", {"paths": [], "last_error": "cellular not ready"})
    advance(hub.CLIENT_STALE_S + 1)
    phone = next(n for n in reg.snapshot() if n["name"] == "phone")
    assert phone["state"] == "down"
    assert phone["reason"] == "stopped reporting"


def test_client_cap_still_applies_after_a_day(monkeypatch, advance):
    monkeypatch.setattr(hub, "CLIENT_MAX", 2)
    reg = hub.Registry([])
    assert reg.note_client("a", {})
    assert reg.note_client("b", {})
    advance(DAY + 1)
    assert all(n["state"] == "down" for n in reg.snapshot())
    assert not reg.note_client("c", {})
    assert reg.note_client("a", {})
    assert {n["name"]: n["state"] for n in reg.snapshot()} == {
        "a": "reporting",
        "b": "down",
    }


@pytest.mark.parametrize(
    "invalid",
    [
        "bad/name",
        "../bad",
        r"bad\name",
        "a.b",
        "UPPER",
        "two words",
        "x",
        "-bad",
        "a" * 33,
        "wan",
        "fixed",
        "phone-3",
    ],
)
def test_invalid_or_conflicting_pins_leave_the_slot_visible(monkeypatch, invalid):
    """DESIGN-hub.md, second example. The static path cannot be displaced."""
    monkeypatch.setenv("HUB_RELAY_NAMES", f"fixed,{invalid},")
    reg = hub.Registry(
        [
            {
                "name": "r",
                "expected_legs": ["wan"],
                "relay_slots": ["phone-1", "phone-2", "phone-3"],
            }
        ]
    )
    (node,) = reg.snapshot()
    assert {p["name"] for p in node["legs"]} == {"wan", "fixed", "phone-2", "phone-3"}
    assert all(p["state"] == "down" and p["lastSeen"] is None for p in node["legs"])


def test_observed_leg_identities_follow_the_documented_priority():
    reg = hub.Registry([{"name": "r"}])
    paths = [
        {"name": "main", "link_id": 1, "interface": "a"},
        {"name": None, "link_id": 4, "interface": "b"},
        {"interface": "c", "relay_endpoint": "other"},
        {"interface": None, "relay_endpoint": "relay"},
        {"name": None, "interface": None, "relay_endpoint": None},
    ]
    reg.note_router("r", {"paths": paths})
    assert len(reg.snapshot()[0]["legs"]) == 4
    reg.note_router("r", None)
    (node,) = reg.snapshot()
    assert [p["name"] for p in node["legs"]] == ["main", "link-4", "c", "relay"]
    assert all(p["missing"] and p["state"] == "down" for p in node["legs"])


def test_pin_matching_own_slot_reserves_it_for_that_relay(monkeypatch):
    """A new relay takes the free slot even when the pinned name looks generic."""
    monkeypatch.setenv("HUB_RELAY_NAMES", "phone-1,")
    reg = hub.Registry([{"name": "r", "relay_slots": ["phone-1", "phone-2"]}])
    reg.note_router("r", {"paths": [path("phone-new", relay_endpoint="relay")]})
    (node,) = reg.snapshot()
    assert node["carrying"] == 1
    assert {p["name"] for p in node["legs"]} == {"phone-1", "phone-new"}
    (reserved,) = [p for p in node["legs"] if p.get("missing")]
    assert reserved["name"] == "phone-1" and reserved["lastSeen"] is None


def test_a_leg_that_is_gone_does_not_go_on_carrying(advance):
    """Its last good report still says contributing, and that is over (#369)."""
    reg = hub.Registry([{"name": "r", "expected_legs": ["cable", "phone"]}])
    both = [path("cable", contributing=True), path("phone", contributing=True)]
    reg.note_router("r", {"paths": both})
    assert reg.snapshot()[0]["carrying"] == 2
    advance(5)
    reg.note_router("r", {"paths": both[:1]})
    gone = _legs(reg)["phone"]
    assert gone["missing"] is True
    assert hub.reads_carrying(gone) is False
