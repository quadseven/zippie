"""Fleet membership survives report loss, including beyond the former day limit."""

import json
from pathlib import Path

import hub


def path(name, **extra):
    return dict(name=name, interface="wan", effective_weight=2, **extra)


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


def test_deployed_roster(monkeypatch):
    manifest = Path(__file__).parents[2] / "deploy/oke/zippie-hub/zippie-hub.yaml"
    routers = json.loads(manifest.read_text().split("hub.json: |")[1].split("---")[0])[
        "routers"
    ]
    monkeypatch.delenv("HUB_RELAY_NAMES", raising=False)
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
