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
    """The lines about changes so far, in order. leg_traffic, which comes every
    minute whatever changes, has test_hub_leg_traffic.py."""
    caplog.set_level(logging.INFO, logger="zippie.hub")

    def lines() -> list[str]:
        said = [r.getMessage() for r in caplog.records]
        return [
            line
            for line in said
            if " leg=" in line and not line.startswith("leg_traffic ")
        ]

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
        # What the router writes when it evicts a leg at sustained total loss:
        # `evicted: {loss:.0f}% loss for {s:.0f} s` in agent.py `_evict_if_dead`,
        # with the policy defaults 100 % and 120 s.
        ({}, {"last_error": "evicted: 100% loss for 120 s"}, "evicted"),
        # And when an evicted leg answers again and climbs the ladder back.
        (
            {},
            {
                "last_error": "evicted, answering again - climbing the proving ladder (1/8)"
            },
            "evicted",
        ),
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


# ---------------------------------------------------------------------------
# A CLIENT THAT GOES SILENT (#695).
#
# The leg log compares one report with the one before it, so a client that
# sends no report at all is invisible in it: its legs read as unchanged until
# it comes back, and nothing says when it was last heard. Noticing that belongs
# on the POLL LOOP, because snapshot() runs only when somebody opens the page.
#
# THE REAL LOOP, TURNED BY HAND. poll_routers is the code under test, with no
# routers to fetch and a stop event that counts cycles instead of waiting, so
# one call is exactly the cycles asked for and the clock is the test's own. A
# test that called a sink directly would pass against a poll loop that never
# calls it, which test_hub_router_health.py names as this repository's most
# expensive recurring defect.
# ---------------------------------------------------------------------------


@pytest.fixture
def clocks(monkeypatch):
    """Both clocks the hub reads, turned by hand.

    A client's last report is stamped with wall time and the leg log reads
    monotonic time, so a test that turned one of them and not the other would
    be measuring a gap the hub never sees.
    """
    clock = Clock()
    monkeypatch.setattr(hub.time, "monotonic", clock)
    monkeypatch.setattr(hub.time, "time", clock)
    return clock


@pytest.fixture
def hub_lines(caplog):
    """Every line the hub logged, in order."""
    caplog.set_level(logging.INFO, logger="zippie.hub")

    def lines() -> list[str]:
        return [r.getMessage() for r in caplog.records if r.name == "zippie.hub"]

    return lines


class Stop:
    """The poll loop's stop event, turned by hand: it runs `cycles` cycles."""

    def __init__(self, clock: Clock, cycles: int) -> None:
        self.clock = clock
        self.cycles = cycles

    def is_set(self) -> bool:
        return self.cycles <= 0

    def wait(self, seconds: float) -> None:
        self.cycles -= 1
        self.clock.now += seconds


@pytest.fixture
def poll(clocks):
    """The REAL poll_routers, run for a number of cycles on the test's clock."""
    reg = hub.Registry([])

    def run(cycles: int = 1) -> None:
        hub.poll_routers(reg, [], Stop(clocks, cycles))

    run.registry = reg
    return run


def test_a_client_that_stops_reporting_is_logged_stale_once_and_not_again(
    poll, clocks, hub_lines
):
    """Box 1 of #695: one line when it goes stale, and none after that."""

    def stale() -> list[str]:
        return [line for line in hub_lines() if line.startswith("client_stale ")]

    poll.registry.note_client("phone-a", {"paths": [leg("wifi", interface="en0")]})

    # The span is CLIENT_STALE_S and the edge is exclusive, which is what the
    # page already does: test_staleness_changes_state_without_expiring_membership
    # in test_client_retention.py keeps a client "reporting" at exactly
    # CLIENT_STALE_S and calls it down one second later. So a cycle at 1000 + 30
    # says nothing, and the next one - the loop's own wait has moved the clock
    # one POLL_INTERVAL_S, to 1035 - is the first that can: 1035 - 1000 = 35.
    clocks.now += hub.CLIENT_STALE_S
    poll()
    assert stale() == []

    poll()
    assert stale() == ["client_stale client=phone-a last_heard_s=35"]

    # Half an hour of further cycles, still silent: nothing more is said.
    poll(cycles=int(1800 / hub.POLL_INTERVAL_S))
    assert stale() == ["client_stale client=phone-a last_heard_s=35"]


def test_a_client_that_reports_again_after_going_stale_says_so_and_compares_its_legs(
    poll, clocks, hub_lines, leg_lines
):
    """Box 2 of #695: one line saying so, and its legs against the last reading."""
    reg = poll.registry
    reg.note_client("phone-a", {"paths": [leg("wifi", interface="en0")]})
    clocks.now += 10
    reg.note_client("phone-a", {"paths": [leg("wifi", interface="en0")]})

    # Three minutes without a report, polled throughout: said once, at 1190.
    clocks.now += 180
    poll(cycles=2)
    assert [line for line in hub_lines() if line.startswith("client_stale ")] == [
        "client_stale client=phone-a last_heard_s=180"
    ]

    # Back at 1200, with the leg down and a `last_error` the hub's reason
    # table reads as `no_reply`. The unseen 190 s is not credited to the up
    # reading, so held_s is the 10 s it was actually seen up - what
    # test_an_unanswered_poll_is_not_a_change requires of a gap - and the line
    # is a change from the last known reading, not a fresh baseline.
    reg.note_client(
        "phone-a",
        {
            "paths": [
                leg(
                    "wifi",
                    interface="en0",
                    **DOWN,
                    last_error="relay x not answering",
                )
            ]
        },
    )
    assert [line for line in hub_lines() if line.startswith("client_reported ")] == [
        "client_reported client=phone-a silent_s=190"
    ]
    assert leg_lines() == [
        "leg_baseline router=phone-a leg=wifi state=up carrying=1 in_bond=1 "
        "rtt_ms=42 reason=none",
        "leg_change router=phone-a leg=wifi from=up to=down carrying=0 "
        "in_bond=0 rtt_ms=none held_s=10 reason=no_reply",
    ]

    # And the count starts again: a client that has reported can go stale again.
    clocks.now += hub.CLIENT_STALE_S + 10
    poll()
    assert [line for line in hub_lines() if line.startswith("client_stale ")] == [
        "client_stale client=phone-a last_heard_s=180",
        "client_stale client=phone-a last_heard_s=40",
    ]


def test_a_stale_client_never_has_its_legs_logged_absent(poll, leg_lines):
    """No report says nothing about a leg, so silence logs no leg line at all."""
    poll.registry.note_client("phone-a", {"paths": [leg("wifi", interface="en0")]})
    before = leg_lines()

    poll(cycles=int(1800 / hub.POLL_INTERVAL_S))

    assert leg_lines() == before
    assert [line for line in leg_lines() if "absent" in line] == []


def test_a_stale_client_is_noticed_by_the_poll_loop_and_not_by_the_page(
    poll, clocks, hub_lines
):
    """The check is on the loop: snapshot runs only when somebody opens the page."""
    poll.registry.note_client("phone-a", {"paths": [leg("wifi", interface="en0")]})
    clocks.now += hub.CLIENT_STALE_S * 10

    poll.registry.snapshot()
    assert [line for line in hub_lines() if line.startswith("client_stale ")] == []

    poll()
    assert [line for line in hub_lines() if line.startswith("client_stale ")] == [
        "client_stale client=phone-a last_heard_s=300"
    ]


def test_only_the_stale_client_is_logged_while_another_keeps_reporting(poll, hub_lines):
    """Each client is judged on its own last report."""
    reg = poll.registry
    reg.note_client("phone-a", {"paths": [leg("wifi", interface="en0")]})
    reg.note_client("phone-b", {"paths": [leg("wifi", interface="en0")]})
    for _ in range(10):
        # Two cycles, 10 s, between reports: inside CLIENT_STALE_S every time.
        poll(cycles=2)
        reg.note_client("phone-a", {"paths": [leg("wifi", interface="en0")]})

    stale = [line for line in hub_lines() if line.startswith("client_stale ")]
    assert len(stale) == 1
    assert stale[0].startswith("client_stale client=phone-b ")


def test_a_stale_client_name_cannot_inject_a_second_log_line(poll, clocks, hub_lines):
    """A report names its own client, so the name reaches a log line."""
    hostile = "phone\nclient_stale client=other last_heard_s=1"
    assert poll.registry.note_client(hostile, {"paths": [leg("wifi", interface="en0")]})
    clocks.now += hub.CLIENT_STALE_S + 5

    poll()

    # log_value keeps [A-Za-z0-9_\-./:] and writes _ for everything else, so
    # the newline, the spaces and the = can neither start a line nor add a key.
    assert [line for line in hub_lines() if line.startswith("client_stale ")] == [
        "client_stale client=phone_client_stale_client_other_last_heard_s_1 "
        "last_heard_s=35"
    ]


def test_a_silence_that_ends_between_two_polls_is_still_named(poll, clocks, hub_lines):
    """34 s of silence and no poll between: the report names it, nothing else does."""
    reg = poll.registry
    reg.note_client("phone-a", {"paths": [leg("wifi", interface="en0")]})
    clocks.now += hub.CLIENT_STALE_S + 4

    reg.note_client("phone-a", {"paths": [leg("wifi", interface="en0")]})

    assert [line for line in hub_lines() if line.startswith("client_")] == [
        "client_reported client=phone-a silent_s=34"
    ]


def test_the_stale_check_reads_the_wall_clock_the_report_was_stamped_with(
    monkeypatch, hub_lines
):
    """Wall and monotonic time hold different values here, so the wrong one fails."""
    wall = Clock()
    mono = Clock()
    mono.now = 500000.0
    monkeypatch.setattr(hub.time, "time", wall)
    monkeypatch.setattr(hub.time, "monotonic", mono)
    reg = hub.Registry([])
    reg.note_client("phone-a", {"paths": [leg("wifi", interface="en0")]})
    wall.now += hub.CLIENT_STALE_S

    hub.poll_routers(reg, [], Stop(wall, 1))
    assert [line for line in hub_lines() if line.startswith("client_stale ")] == []

    hub.poll_routers(reg, [], Stop(wall, 1))
    assert [line for line in hub_lines() if line.startswith("client_stale ")] == [
        "client_stale client=phone-a last_heard_s=35"
    ]


def test_a_hostile_client_name_cannot_inject_a_line_into_client_reported(
    poll, clocks, hub_lines
):
    """The name reaches the resumed line too, so it goes through log_value there."""
    hostile = "phone\nclient_reported client=other silent_s=1"
    assert poll.registry.note_client(hostile, {"paths": [leg("wifi", interface="en0")]})
    clocks.now += hub.CLIENT_STALE_S + 5
    poll()

    assert poll.registry.note_client(hostile, {"paths": [leg("wifi", interface="en0")]})

    assert [line for line in hub_lines() if line.startswith("client_reported ")] == [
        "client_reported client=phone_client_reported_client_other_silent_s_1 "
        "silent_s=40"
    ]


def test_the_stale_check_runs_on_a_loop_that_has_a_router_in_its_list(
    clocks, hub_lines
):
    """One router in the list: its cycle must not stand in for the stale check."""
    routers = [
        {
            "name": "r0",
            "label": "Router 0",
            # Nothing listens on port 9, so the poll fails at once.
            "status_url": "http://127.0.0.1:9/api/status",
        }
    ]
    reg = hub.Registry(routers)
    reg.note_client("phone-a", {"paths": [leg("wifi", interface="en0")]})
    clocks.now += hub.CLIENT_STALE_S + 5

    hub.poll_routers(reg, routers, Stop(clocks, 1))

    assert [line for line in hub_lines() if line.startswith("client_stale ")] == [
        "client_stale client=phone-a last_heard_s=35"
    ]


def test_a_report_at_exactly_the_stale_span_is_not_a_silence_and_one_second_more_is(
    poll, clocks, hub_lines
):
    """The edge note_client uses is the page's: 30 s is reporting, 31 s is stale."""
    reg = poll.registry

    def reported() -> list[str]:
        return [line for line in hub_lines() if line.startswith("client_reported ")]

    reg.note_client("phone-a", {"paths": [leg("wifi", interface="en0")]})
    clocks.now += hub.CLIENT_STALE_S
    assert reg.snapshot()[-1]["state"] == "reporting"
    reg.note_client("phone-a", {"paths": [leg("wifi", interface="en0")]})
    assert reported() == []

    clocks.now += hub.CLIENT_STALE_S + 1
    assert reg.snapshot()[-1]["state"] == "down"
    reg.note_client("phone-a", {"paths": [leg("wifi", interface="en0")]})
    assert reported() == ["client_reported client=phone-a silent_s=31"]
