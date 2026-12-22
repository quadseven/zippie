"""Every change of every leg, by name, in the hub's log (#690).

The failure: a phone leg carried for 22 minutes and left, and the hub had
logged only a count of carrying legs. Nobody could say which leg it was, when
it dropped or how long it had lasted.

The seam under test is the one that matters: a router's status document goes
in through Registry.note_router (a client's report through note_client), and
log records come out. Nothing between the two is stubbed except the clock.
"""

from __future__ import annotations

import logging
from pathlib import Path

import pytest

import hub

REPO = Path(__file__).resolve().parents[2]


class Clock:
    """The monotonic clock, turned by hand."""

    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


@pytest.fixture
def clock(monkeypatch):
    clock = Clock()
    monkeypatch.setattr(hub.time, "monotonic", clock)
    return clock


@pytest.fixture
def leg_lines(caplog):
    """The leg lines logged so far, in order."""
    caplog.set_level(logging.INFO, logger="zippie.hub")

    def lines() -> list[str]:
        return [r.getMessage() for r in caplog.records if " leg=" in r.getMessage()]

    return lines


@pytest.fixture
def feed(clock):
    """Give the hub one status document per poll interval, as the poller does."""
    reg = hub.Registry([{"name": "router-a", "status_url": "http://192.0.2.1/"}])

    def send(*paths, seconds=hub.POLL_INTERVAL_S, **document):
        """The document holds for `seconds`, polled all the way through."""
        polls = max(1, round(seconds / hub.POLL_INTERVAL_S))
        for _ in range(polls):
            reg.note_router("router-a", {"paths": list(paths), **document})
            clock.now += hub.POLL_INTERVAL_S

    send.registry = reg
    return send


def leg(name="phone-1", **fields):
    """A phone leg carrying normally, unless a field says otherwise."""
    return {
        "name": name,
        "interface": None,
        "relay_endpoint": "192.0.2.77:51900",
        "dynamic": True,
        "state": "up",
        "rtt_ms": 41.6,
        "effective_weight": 10,
        "in_bond": True,
        "last_error": None,
        **fields,
    }


def wire(**fields):
    return leg("wire", interface="eth0", relay_endpoint="", dynamic=False, **fields)


DOWN = {"state": "down", "rtt_ms": None, "effective_weight": 0, "in_bond": False}


def test_a_phone_leg_that_carries_and_leaves_is_dated_by_name(feed, leg_lines):
    """The night this exists for: 22 minutes of carrying, then gone."""
    feed(wire(), seconds=60)
    feed(wire(), leg(), seconds=22 * 60)
    feed(wire(), seconds=60)

    assert leg_lines() == [
        "leg_baseline router=router-a leg=wire state=up carrying=1 in_bond=1 "
        "rtt_ms=42 reason=none",
        "leg_change router=router-a leg=phone-1 from=absent to=up carrying=1 "
        "in_bond=1 rtt_ms=42 held_s=60 reason=none",
        "leg_change router=router-a leg=phone-1 from=up to=absent carrying=0 "
        "in_bond=0 rtt_ms=none held_s=1320 reason=lease_ended",
    ]


def test_nothing_is_logged_while_nothing_changes(feed, leg_lines):
    feed(wire(), leg())
    baseline = len(leg_lines())
    # A measurement that moves is not a change of the leg.
    for rtt in range(40, 60):
        feed(wire(), leg(rtt_ms=rtt, last_error=f"note {rtt}"))
    assert baseline == 2
    assert len(leg_lines()) == baseline


def test_a_round_trip_under_a_millisecond_is_still_one_measured(feed, leg_lines):
    feed(wire(rtt_ms=0.3))
    assert " rtt_ms=1 " in leg_lines()[0]


def test_the_first_report_after_a_start_is_a_baseline(feed, leg_lines):
    feed(wire(), leg(**DOWN), declared_relays=["phone-1", "phone-2"])
    lines = leg_lines()
    assert [line.split(" ", 3)[:3] for line in lines] == [
        ["leg_baseline", "router=router-a", "leg=wire"],
        ["leg_baseline", "router=router-a", "leg=phone-1"],
        ["leg_baseline", "router=router-a", "leg=phone-2"],
    ]
    # Declared and not reported: absent, never "down", because no row said down.
    assert " state=absent " in lines[2]


def test_a_failed_poll_before_the_first_report_does_not_use_up_the_baseline(
    feed, leg_lines
):
    feed.registry.note_router("router-a", None, reachable=False)
    assert leg_lines() == []
    feed(wire())
    assert leg_lines()[0].startswith("leg_baseline ")


def test_a_leg_that_stops_carrying_is_a_change_even_when_its_state_is_not(
    feed, leg_lines
):
    """Being up and carrying are different facts, and the second is the question."""
    feed(leg(), seconds=100)
    feed(leg(effective_weight=0, shed_for_latency=True, in_bond=False))
    assert leg_lines()[-1] == (
        "leg_change router=router-a leg=phone-1 from=up to=up carrying=0 "
        "in_bond=0 rtt_ms=42 held_s=100 reason=shed_for_latency"
    )


def test_a_leg_that_lost_its_uplink_is_down_and_not_absent(feed, leg_lines):
    """The router clears `interface` on such a row but goes on reporting it."""
    feed(wire())
    feed(wire(**DOWN) | {"interface": None, "last_error": "uplink x lost its address"})
    assert " from=up to=down " in leg_lines()[-1]
    assert leg_lines()[-1].endswith(" reason=lost_address")


def test_an_unanswered_poll_is_not_a_leg_leaving(feed, clock, leg_lines):
    """No report says nothing about a leg. router_health already says no answer."""
    feed(leg(), seconds=60)
    before = len(leg_lines())
    for _ in range(120):
        feed.registry.note_router("router-a", None, reachable=False)
        clock.now += hub.POLL_INTERVAL_S
    assert len(leg_lines()) == before

    feed(leg(**DOWN))
    # Ten unseen minutes are not claimed as ten minutes of "up".
    held = int(leg_lines()[-1].split("held_s=")[1].split(" ")[0])
    assert 55 <= held <= 65


def flap(feed, changes):
    """That many changes, one a poll, starting from an up leg."""
    for i in range(changes):
        feed(leg(**DOWN) if i % 2 == 0 else leg())


def test_ten_changes_are_all_logged(feed, leg_lines):
    feed(leg())
    flap(feed, 10)
    assert [line.split(" ")[0] for line in leg_lines()[1:]] == ["leg_change"] * 10


def test_a_flapping_leg_is_summarised_until_it_settles(feed, leg_lines):
    feed(leg())
    flap(feed, 41)
    lines = leg_lines()[1:]
    assert [line.split(" ")[0] for line in lines] == ["leg_change"] * 10 + [
        "leg_flapping"
    ]
    assert lines[-1] == (
        "leg_flapping router=router-a leg=phone-1 changes=11 window_s=300"
    )

    # Settled, and the log ends knowing where: a cap that swallowed the final
    # state would leave the reader guessing again.
    feed(leg(**DOWN), seconds=400)
    assert len(leg_lines()) == 13
    settled = leg_lines()[-1]
    assert settled.startswith(
        "leg_settled router=router-a leg=phone-1 state=down carrying=0 in_bond=0 "
    )
    assert " changes=41 " in settled

    # And the leg is back to one line per change.
    feed(leg())
    assert leg_lines()[-1].startswith("leg_change ")


def test_a_flapping_leg_does_not_hide_another(feed, leg_lines):
    feed(leg(), wire())
    for i in range(30):
        feed(leg(**DOWN) if i % 2 == 0 else leg(), wire())
    feed(leg(), wire(**DOWN))
    assert leg_lines()[-1].startswith("leg_change router=router-a leg=wire ")


def test_ten_changes_spread_over_an_hour_are_not_a_flap(feed, leg_lines):
    feed(leg())
    for i in range(20):
        feed(leg(**DOWN) if i % 2 == 0 else leg(), seconds=180)
    assert [line.split(" ")[0] for line in leg_lines()[1:]] == ["leg_change"] * 20


def test_a_clients_legs_are_logged_too(clock, leg_lines):
    reg = hub.Registry([])
    reg.note_client("phone-a", {"paths": [leg("wifi", interface="en0")]})
    clock.now += 10
    reg.note_client("phone-a", {"paths": [leg("wifi", interface="en0", **DOWN)]})
    assert [line.split(" ")[0] for line in leg_lines()] == [
        "leg_baseline",
        "leg_change",
    ]
    assert " router=phone-a leg=wifi from=up to=down " in leg_lines()[1]
    assert " held_s=10 " in leg_lines()[1]


def test_a_client_and_a_router_of_one_name_are_two_nodes(feed, leg_lines):
    feed(wire())
    feed.registry.note_client("router-a", {"paths": [leg("wifi", interface="en0")]})
    assert [line.split(" ")[0] for line in leg_lines()] == ["leg_baseline"] * 2


def test_free_text_and_addresses_never_reach_a_leg_line(feed, leg_lines):
    secret = "hunter2"
    feed(wire())
    feed(
        wire(
            state=f"up {secret}",
            rtt_ms="198.51.100.9",
            in_bond=False,
            last_error=f"relay 198.51.100.9:51900 said {secret}\nleg_change leg=fake",
        ),
        # No name and no link id: the only thing left to call it is an address.
        {**leg(), "name": None},
        leg("two words\nleg_change router=x"),
    )
    lines = leg_lines()[1:]
    assert len(lines) == 3
    text = "\n".join(lines)
    assert secret not in text
    assert "198.51.100.9" not in text and "192.0.2.77" not in text
    assert text.count("\n") == 2
    assert " to=unknown " in lines[0] and lines[0].endswith(" reason=other")
    assert " rtt_ms=none " in lines[0]
    assert " leg=unnamed " in lines[1]
    # Still key=value, one value each, whatever the name held.
    assert all(part.count("=") == 1 for line in lines for part in line.split(" ")[1:])


def test_new_names_without_end_do_not_grow_the_log_or_the_hub(clock, leg_lines):
    """A client's rows without an uplink are outside note_client's own limit."""
    reg = hub.Registry([])
    for batch in range(4):
        rows = [{"name": f"leg-{batch}-{i}", "state": "down"} for i in range(500)]
        assert reg.note_client("phone-a", {"paths": rows})
        clock.now += 5
    # Each report can retire one full set and name another, and no more.
    assert len(leg_lines()) <= hub.CLIENT_LEG_MAX * (1 + 3 * 2)


@pytest.mark.parametrize(
    "paths",
    [
        None,
        "nonsense",
        [None, 3, "leg"],
        [{"interface": "eth0", "state": ["up"], "rtt_ms": 10**400, "name": {}}],
        [{"interface": "eth0", "rtt_ms": float("nan"), "last_error": ["x"]}],
        [{"name": "wire", "effective_weight": "10", "in_bond": "yes"}],
    ],
)
def test_a_malformed_document_does_not_stop_the_poll(feed, paths):
    """This runs on the poll loop, where one exception ends all polling."""
    feed(wire())
    feed.registry.note_router("router-a", {"paths": paths})
    feed(wire())


@pytest.mark.parametrize(
    ("document", "fields", "reason"),
    [
        ({}, {"last_error": "relay x silent for 9s (stale after 6s)"}, "silent"),
        ({}, {"last_error": "relay x not answering"}, "no_reply"),
        ({}, {"last_error": "leg silent: no frame received"}, "silent"),
        ({}, {"last_error": "uplink x lost its default route"}, "lost_default_route"),
        ({}, {"last_error": "no matching uplink interface"}, "no_interface"),
        ({}, {"last_error": "healthy, held out of bond until proven (1/8)"}, "proving"),
        ({}, {"on_probation": True, "last_error": "on probation - x"}, "on_probation"),
        (
            {"bond_standdown": True, "declared_relays": ["phone-1"]},
            {},
            "bond_standdown",
        ),
        ({"declared_relays": ["phone-1"]}, {}, "no_round_trip"),
        ({}, {}, "none"),
    ],
)
def test_the_reason_is_a_fixed_word_for_what_the_router_said(
    feed, leg_lines, document, fields, reason
):
    feed(leg())
    feed(leg(**DOWN) | fields, **document)
    assert leg_lines()[-1].endswith(f" reason={reason}")


def test_every_phrase_the_hub_reads_is_one_the_router_writes():
    """A reworded router message would otherwise turn into `other` unnoticed."""
    agent = REPO / "travel" / "bond-agent" / "zippie"
    source = "\n".join(p.read_text() for p in sorted(agent.glob("*.py")))
    assert [p for p, _ in hub.LEG_REASON_PHRASES if p not in source] == []
