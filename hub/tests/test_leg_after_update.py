"""Did a phone's leg come back well after its app was updated (#715).

The answer decides whether a second phone may have the build, and two of the
verdicts stop the build for good. So the cases that matter most here are the ones
where a healthy leg must NOT be called worse or lost.

A router's status document goes in through Registry.note_router, as the poller
sends it, and the verdict comes out of Registry.leg_after_update, or over HTTP.
Only the clock is ours. Expected verdicts come from the ticket's rule: over any
whole 15 minutes the leg is up in 95% of the readings, carries at least once in
every 3 minutes, moves bytes both ways and has a measured round trip.
"""

from __future__ import annotations

import http.client
import json
import threading
import time
from http.server import ThreadingHTTPServer
from pathlib import Path

import pytest

import hub

START = 1_800_000_000.0
MIN = 60
FIXTURE = Path(__file__).parent / "fixtures" / "legs-around-an-update.json"


class Fleet:
    """One router, polled every five seconds by a clock turned by hand."""

    def __init__(self, monkeypatch) -> None:
        self.now = START
        self.bytes = 0
        monkeypatch.setattr(hub.time, "time", lambda: self.now)
        self.routers = [{"name": "router-a", "status_url": "http://192.0.2.1/"}]
        self.registry = hub.Registry(self.routers)

    def poll(self, status: dict | None) -> None:
        self.registry.note_router("router-a", status, reachable=status is not None)
        self.now += hub.POLL_INTERVAL_S

    def run(self, seconds: float, carrying=lambda n: True, **fields) -> float:
        """Readings of phone-a for `seconds`. `carrying` is asked by reading."""
        for n in range(round(seconds / hub.POLL_INTERVAL_S)):
            self.poll({"paths": [self.leg(carrying(n), **fields)]})
        return self.now

    def leg(self, carrying: bool = True, *, both_ways: bool = True, **fields) -> dict:
        self.bytes += 5000
        return {
            "name": "phone-a",
            "interface": None,
            "relay_endpoint": "192.0.2.77:51900",
            "dynamic": True,
            "state": "up",
            "rtt_ms": 80.0,
            "effective_weight": 10,
            "in_bond": carrying,
            "link_tx_bytes": self.bytes,
            "link_rx_bytes": self.bytes if both_ways else 0,
            **fields,
        }

    def away(self, seconds: float) -> None:
        for _ in range(round(seconds / hub.POLL_INTERVAL_S)):
            self.poll(None)

    def ask(self, before: float, since: float | None = None, leg="phone-a") -> dict:
        return self.registry.leg_after_update(
            leg, before, before if since is None else since
        )


@pytest.fixture
def fleet(monkeypatch):
    return Fleet(monkeypatch)


def half(n: int) -> bool:
    """Carrying in every second reading: a slow phone leg on an ordinary day."""
    return n % 2 == 0


# --- carried ----------------------------------------------------------------


def test_a_leg_that_carries_for_15_minutes_after_the_update_carried(fleet):
    updated = fleet.run(16 * MIN)
    fleet.run(16 * MIN)
    answer = fleet.ask(updated)
    assert answer["verdict"] == "carried"
    assert answer["leg"] == "phone-a"
    for window in ("before", "after"):
        assert answer[window]["up"] == 1.0
        assert answer[window]["carrying"] == 1.0
        assert answer[window]["rtt_ms"] == 80
        assert answer[window]["failed"] == []
        assert answer[window]["seconds"] == 15 * MIN


def test_carrying_in_half_of_the_readings_is_enough_when_it_was_so_before(fleet):
    updated = fleet.run(16 * MIN, half)
    fleet.run(16 * MIN, half)
    assert fleet.ask(updated)["verdict"] == "carried"


def test_degraded_is_up(fleet):
    """The router calls a slow leg degraded, and it carries all the same."""
    updated = fleet.run(16 * MIN, state="degraded")
    fleet.run(16 * MIN, state="degraded")
    assert fleet.ask(updated)["verdict"] == "carried"


def test_idle_for_the_first_15_minutes_and_good_in_a_later_15_carried(fleet):
    updated = fleet.run(16 * MIN)
    fleet.run(17 * MIN, lambda n: False)
    assert fleet.ask(updated)["verdict"] == "not yet"
    fleet.run(16 * MIN)
    assert fleet.ask(updated)["verdict"] == "carried"


def test_a_good_window_stays_good_when_the_leg_fails_later(fleet):
    updated = fleet.run(16 * MIN)
    fleet.run(16 * MIN)
    fleet.run(20 * MIN, lambda n: False)
    assert fleet.ask(updated)["verdict"] == "carried"


def test_the_window_is_15_whole_minutes(fleet):
    updated = fleet.run(16 * MIN)
    # 180 readings span 895 seconds from the first to the last.
    fleet.run(15 * MIN)
    assert fleet.ask(updated)["verdict"] == "not yet"
    fleet.run(5)
    assert fleet.ask(updated)["verdict"] == "carried"


# --- one part of the rule at a time -----------------------------------------


def only_failure(answer: dict) -> list[str]:
    assert answer["verdict"] != "carried"
    return answer["after"]["failed"]


def test_only_up_fails(fleet):
    updated = fleet.run(16 * MIN)
    for n in range(192):
        # One reading in ten is down, and none of the rest is quiet for long.
        down = {"state": "down", "in_bond": False} if n % 10 == 0 else {}
        fleet.poll({"paths": [fleet.leg(**down)]})
    answer = fleet.ask(updated)
    assert only_failure(answer) == ["up"]
    assert answer["verdict"] == "worse"


def test_only_carrying_fails(fleet):
    updated = fleet.run(16 * MIN)
    # Carries for a minute, then is quiet for five, all the time up.
    fleet.run(24 * MIN, lambda n: n % 72 < 12)
    answer = fleet.ask(updated)
    assert only_failure(answer) == ["carrying"]
    assert answer["verdict"] == "lost again"


def test_only_bytes_fails(fleet):
    updated = fleet.run(16 * MIN)
    fleet.run(16 * MIN, both_ways=False)
    answer = fleet.ask(updated)
    assert only_failure(answer) == ["bytes"]
    assert answer["after"]["bytes_received"] == 0 < answer["after"]["bytes_sent"]
    assert answer["verdict"] == "worse"


def test_only_the_round_trip_fails(fleet):
    updated = fleet.run(16 * MIN)
    fleet.run(16 * MIN, rtt_ms=None)
    answer = fleet.ask(updated)
    assert only_failure(answer) == ["round_trip"]
    assert answer["verdict"] == "worse"


# --- worse, not yet, lost again ---------------------------------------------


def test_present_and_carrying_nothing_is_not_yet(fleet):
    updated = fleet.run(16 * MIN)
    fleet.run(30 * MIN, lambda n: False)
    answer = fleet.ask(updated)
    assert answer["verdict"] == "not yet"
    assert answer["after"]["up"] == 1.0
    assert answer["after"]["carrying"] == 0


def test_carrying_less_than_half_as_often_as_before_is_worse(fleet):
    updated = fleet.run(16 * MIN)
    fleet.run(16 * MIN, lambda n: n % 5 < 2)
    answer = fleet.ask(updated)
    assert answer["after"]["failed"] == [], "it meets the rule, and is still worse"
    assert answer["verdict"] == "worse"


def test_bad_before_and_the_same_after_is_not_worse(fleet):
    def flaky(minutes):
        for n in range(minutes * 12):
            down = {"state": "down", "in_bond": False} if n % 10 == 0 else {}
            fleet.poll({"paths": [fleet.leg(**down)]})
        return fleet.now

    updated = flaky(16)
    flaky(16)
    answer = fleet.ask(updated)
    assert answer["before"]["failed"] == answer["after"]["failed"] == ["up"]
    assert answer["verdict"] == "not yet"


def test_bad_before_and_good_after_carried(fleet):
    for n in range(192):
        down = {"state": "down", "in_bond": False} if n % 10 == 0 else {}
        fleet.poll({"paths": [fleet.leg(**down)]})
    updated = fleet.now
    fleet.run(16 * MIN)
    answer = fleet.ask(updated)
    assert answer["before"]["failed"] == ["up"]
    assert answer["verdict"] == "carried"


def test_a_leg_that_starts_late_is_not_called_worse_while_it_proves_itself(fleet):
    """20 minutes asleep, 5 minutes carrying: the 15 minutes begin when it does."""
    updated = fleet.run(16 * MIN)
    fleet.run(20 * MIN, lambda n: False)
    fleet.run(5 * MIN)
    assert fleet.ask(updated)["verdict"] == "not yet"


def test_carried_and_then_quiet_for_more_than_3_minutes_is_lost_again(fleet):
    updated = fleet.run(16 * MIN)
    fleet.run(5 * MIN)
    fleet.run(3 * MIN - 5, lambda n: False)
    assert fleet.ask(updated)["verdict"] == "not yet"
    fleet.run(15, lambda n: False)
    assert fleet.ask(updated)["verdict"] == "lost again"


def test_a_leg_that_leaves_the_report_is_lost_again(fleet):
    updated = fleet.run(16 * MIN)
    fleet.run(5 * MIN)
    for _ in range(48):
        fleet.poll({"paths": []})
    assert fleet.ask(updated)["verdict"] == "lost again"


def test_lost_and_then_good_for_15_minutes_carried(fleet):
    updated = fleet.run(16 * MIN)
    fleet.run(5 * MIN)
    fleet.run(5 * MIN, lambda n: False)
    fleet.run(16 * MIN)
    assert fleet.ask(updated)["verdict"] == "carried"


# --- the router is away -----------------------------------------------------


def test_away_in_the_middle_stops_the_clock_and_it_goes_on_after(fleet):
    updated = fleet.run(16 * MIN)
    left = fleet.run(8 * MIN)
    fleet.away(40 * MIN)
    answer = fleet.ask(updated)
    assert answer["verdict"] == "cannot judge"
    assert answer["router"] == {"answering": False, "since": int(left)}

    back = fleet.now
    fleet.run(4 * MIN)
    answer = fleet.ask(updated)
    assert answer["verdict"] == "not yet", "12 of the 15 minutes have been seen"
    assert answer["router"] == {"answering": True, "since": int(back)}
    fleet.run(4 * MIN)
    assert fleet.ask(updated)["verdict"] == "carried"


def test_away_the_whole_time(fleet):
    updated = fleet.run(16 * MIN)
    fleet.away(30 * MIN)
    answer = fleet.ask(updated)
    assert answer["verdict"] == "cannot judge"
    assert answer["after"] is None
    assert answer["router"] == {"answering": False, "since": int(updated)}


def test_away_in_the_15_minutes_before_the_update(fleet):
    fleet.run(16 * MIN)
    fleet.away(10 * MIN)
    updated = fleet.run(5 * MIN)
    fleet.run(16 * MIN)
    answer = fleet.ask(updated)
    assert answer["verdict"] == "carried"
    assert answer["before"]["seconds"] == 15 * MIN, "5 minutes, and 10 from earlier"


def test_one_missed_poll_is_not_a_router_that_is_away(fleet):
    updated = fleet.run(16 * MIN)
    fleet.run(8 * MIN)
    fleet.poll(None)
    answer = fleet.ask(updated)
    assert answer["verdict"] == "not yet"
    assert answer["router"] == {"answering": True, "since": int(START)}


def test_a_bond_that_is_stood_down_says_nothing_about_a_leg(fleet):
    updated = fleet.run(16 * MIN)
    fleet.run(5 * MIN)
    for _ in range(120):
        down = fleet.leg(False, state="down", rtt_ms=None, effective_weight=0)
        fleet.poll({"paths": [down], "bond_standdown": True})
    answer = fleet.ask(updated)
    assert answer["verdict"] == "cannot judge"
    assert answer["router"]["answering"] is True
    fleet.run(11 * MIN)
    assert fleet.ask(updated)["verdict"] == "carried"


# --- readings that are missing ----------------------------------------------


def test_a_hub_that_started_after_the_update_cannot_judge(fleet):
    updated = START - 20 * MIN
    fleet.run(30 * MIN)
    answer = fleet.ask(updated)
    assert answer["verdict"] == "cannot judge"
    assert answer["before"] is None


def test_half_a_window_before_the_update_is_not_compared_with(fleet):
    updated = fleet.run(8 * MIN)
    fleet.run(30 * MIN)
    answer = fleet.ask(updated)
    assert (answer["verdict"], answer["before"]) == ("cannot judge", None)


def test_a_gap_while_the_router_answered_is_unknown_and_not_carried(fleet):
    updated = fleet.run(16 * MIN)
    fleet.run(10 * MIN)
    fleet.now += 5 * MIN  # nobody asked the router
    fleet.run(10 * MIN)
    assert fleet.ask(updated)["verdict"] == "unknown"
    fleet.run(6 * MIN)
    assert fleet.ask(updated)["verdict"] == "carried", "15 minutes without a gap"


def test_a_gap_before_the_update_is_unknown(fleet):
    fleet.run(10 * MIN)
    fleet.now += 5 * MIN
    updated = fleet.run(10 * MIN)
    fleet.run(16 * MIN)
    assert fleet.ask(updated)["verdict"] == "unknown"


def test_a_poller_that_stopped_is_unknown(fleet):
    updated = fleet.run(16 * MIN)
    fleet.run(5 * MIN)
    fleet.now += 2 * MIN
    assert fleet.ask(updated)["verdict"] == "unknown"


def test_a_leg_nobody_has_seen_is_unknown(fleet):
    updated = fleet.run(16 * MIN)
    fleet.run(16 * MIN)
    assert fleet.ask(updated, leg="phone-z")["verdict"] == "unknown"


def test_no_window_is_put_together_from_both_sides_of_a_gap(fleet):
    """6 good minutes, a gap, 9 good minutes. That is not 15 whole minutes."""
    updated = fleet.run(16 * MIN)
    fleet.run(10 * MIN, lambda n: False)
    fleet.run(6 * MIN)
    fleet.now += 5 * MIN
    fleet.run(9 * MIN + 10)
    assert fleet.ask(updated)["verdict"] == "unknown"


def test_a_counter_that_starts_again_is_not_counted_as_traffic(fleet):
    updated = fleet.run(16 * MIN)
    fleet.run(8 * MIN)
    fleet.bytes = 0
    fleet.run(8 * MIN)
    after = fleet.ask(updated)["after"]
    # 5000 bytes a reading each way: 180 steps between 181 readings, and the one
    # step on which the counter went back moved nothing that can be known.
    assert after["bytes_sent"] == 179 * 5000


# --- what the hub keeps -----------------------------------------------------


def test_the_readings_reach_back_at_least_an_hour_and_do_not_grow_without_end(fleet):
    updated = fleet.run(20 * MIN)
    fleet.run(16 * MIN)
    fleet.run(3 * 60 * MIN, lambda n: False)
    assert fleet.ask(updated)["verdict"] == "carried"
    fleet.run(5 * 60 * MIN)
    kept = fleet.registry._leg_history["router-a"].readings
    assert len(kept) == hub.LEG_HISTORY_READINGS
    assert fleet.ask(updated)["verdict"] == "cannot judge"


def test_the_longest_history_is_judged_quickly(fleet):
    """The poll loop shares this process, and the answer is not cached.

    Counted in processor time of this thread, so that a busy machine does not
    fail it. Judging takes under 1 second of it, also when the machine is
    overloaded. Two seconds leave room for a slower processor, and are far below
    the 7 seconds it takes when each window is measured from the update again.
    """
    updated = fleet.run(16 * MIN)
    fleet.run(4 * 60 * MIN - 16 * MIN, lambda n: n % 5 < 2)
    began = time.thread_time()
    assert fleet.ask(updated)["verdict"] == "worse"
    assert time.thread_time() - began < 2.0


# --- the recorded update ----------------------------------------------------


def replay(fleet: Fleet, recorded: dict, shift: int) -> dict:
    """The answer for a leg whose recorded readings go through the hub again."""
    in_bond = recorded["in_bond_every_5s"]
    sent = received = 0

    def reading(state, weight, rtt, tx, rx, carrying):
        nonlocal sent, received
        sent, received = sent + tx, received + rx
        row = fleet.leg(carrying, state=state, rtt_ms=rtt, effective_weight=weight)
        return {**row, "link_tx_bytes": sent, "link_rx_bytes": received}

    series = recorded["router_series"]
    for n, (state, weight, rtt, tx_bps, rx_bps) in enumerate([*series, *series[:8]]):
        moved = [round(bps * hub.POLL_INTERVAL_S / 8) for bps in (tx_bps, rx_bps)]
        carrying = in_bond[(n + shift) % len(in_bond)]
        fleet.poll({"paths": [reading(state, weight, rtt, *moved, carrying)]})
    # Between two polls, so that no reading is both before and after it.
    updated = fleet.now - 1

    after = recorded["after_15_min"]
    count = after["readings"]
    # A millisecond over, so that rounding does not end them short of 15 minutes.
    step = 15 * MIN / (count - 1) + 0.001
    for n in range(count):
        up = "up" if n < after["up"] else "down"
        share = after["carrying"] / count
        carrying = int((n + 1) * share) > int(n * share)
        moved = after["bytes"] // count // 2
        fleet.registry.note_router(
            "router-a",
            {"paths": [reading(up, 16, after["rtt_ms"], moved, moved, carrying)]},
        )
        fleet.now += step
    return fleet.ask(updated)


# Counted in the recordings, not by the hub: in the bond in 27 of the 48 readings
# before, and carrying in 106 of 119 and in 56 of 120 after.
@pytest.mark.parametrize(
    ("name", "before", "after"),
    [("phone-a", 27, 106 / 119), ("phone-b", 27, 56 / 120)],
)
def test_the_recorded_update_gets_the_verdict_a_person_gave(
    monkeypatch, name, before, after
):
    """2026-12-22: both phones were updated, watched for 15 minutes and passed.

    "Passed" is the person's answer, and so the expected verdict.

    What was recorded: the router's own series before the update (180 points:
    state, weight, round trip, rates), four minutes of whether each leg was held
    out of the bond, and for the 15 minutes after it only totals. So two things
    here are laid out and not recorded: the four minutes are repeated to cover the
    15 before, starting at each of their readings in turn, and the totals after are
    spread evenly. How long the quiet times after it were is not known.
    """
    recorded = json.loads(FIXTURE.read_text(encoding="utf-8"))["legs"][name]
    for shift in range(len(recorded["in_bond_every_5s"])):
        answer = replay(Fleet(monkeypatch), recorded, shift)
        assert answer["verdict"] == "carried", shift
        assert answer["before"]["failed"] == [], shift
        # 181 readings are four times the 48 less 11, and of those 11 none or all
        # may be carrying.
        assert (4 * before - 11) / 181 <= answer["before"]["carrying"] + 0.0005
        assert answer["before"]["carrying"] - 0.0005 <= 4 * before / 181
        assert answer["after"]["carrying"] == pytest.approx(after, abs=0.001)


# --- over HTTP --------------------------------------------------------------


@pytest.fixture
def get(fleet):
    srv = ThreadingHTTPServer(
        ("127.0.0.1", 0), hub.make_handler(fleet.registry, fleet.routers)
    )
    srv.daemon_threads = True
    threading.Thread(
        target=srv.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True
    ).start()

    def ask(query: str) -> tuple[int, dict]:
        conn = http.client.HTTPConnection(*srv.server_address, timeout=5)
        try:
            conn.request("GET", f"/api/leg-after-update?{query}")
            answer = conn.getresponse()
            return answer.status, json.loads(answer.read())
        finally:
            conn.close()

    yield ask
    srv.shutdown()
    srv.server_close()


def test_the_cluster_job_gets_what_it_reads(fleet, get):
    """The fields and types that the job takes from the answer."""
    updated = fleet.run(16 * MIN)
    fleet.run(16 * MIN)
    code, answer = get(f"leg=phone-a&before={int(updated)}&since={int(updated)}")
    assert (code, answer["verdict"]) == (200, "carried")
    assert type(answer["before"]["bytes"]) is int and answer["before"]["bytes"] > 0
    assert type(answer["router"]["answering"]) is bool
    assert type(answer["router"]["since"]) is int


def test_before_the_first_poll_it_cannot_judge(get):
    code, answer = get("leg=phone-a&before=1800000000&since=1800000000")
    assert (code, answer["verdict"]) == (200, "cannot judge")
    assert answer["router"] == {"answering": False, "since": int(START)}


@pytest.mark.parametrize(
    "query",
    [
        "",
        "leg=phone-a",
        "leg=phone-a&before=1&since=x",
        "leg=phone-a&before=nan&since=nan",
        "leg=phone-a&before=1&since=inf",
        "leg=phone-a&before=2&since=1",
        "leg=../etc&before=1&since=2",
        "leg=" + "a" * 65 + "&before=1&since=2",
    ],
)
def test_a_question_that_makes_no_sense_is_a_400(get, query):
    code, answer = get(query)
    assert code == 400
    assert "error" in answer


def test_a_hub_with_no_router_cannot_be_asked():
    assert hub.Registry([]).leg_after_update("phone-a", 1.0, 2.0) is None
