"""The usage ledger: measured bytes per leg, per billing period (#375).

Two halves, written in this order on purpose.

The first half CHARACTERIZES the agent. It drives BondAgent through the same
public calls the run loop makes (load_usage_state, roll_usage_period,
accumulate_usage, save_usage_state) and reaches into no private attribute, so
it passed on the code before the ledger was moved out and has to keep passing
after. A move that changed what these say is not a move.

The second half drives zippie.usage_ledger.UsageLedger directly, with the
in-memory counter adapter and an injected clock, which is the seam the move
exists to create: the usage rules can now be exercised without an agent, a
transport or a patched time module.
"""

from __future__ import annotations

import json
from datetime import date

import pytest

from zippie.models import PathRuntime
from zippie.store import DATE_TRUST_HOLD_S, DATE_TRUST_MIN_CHECKS, LegStore, UsageStore
from zippie.usage_ledger import MemoryLinkCounters, UsageLedger

# ------------------------------------------------------------------ helpers --


def _agent(tmp_path):
    from zippie.agent import BondAgent
    from zippie.config import parse_config

    return BondAgent(
        parse_config(
            {
                "agent": {
                    "private_key": "cGtleQ==",
                    "state_dir": str(tmp_path),
                    "run_dir": str(tmp_path / "run"),
                },
                "home": {
                    "endpoint": "home.example:51900",
                    "server_public_key": "c2VydmVy",
                    "address_cidr": "192.0.2.10/24",
                    "ports": [51900],
                },
                "policy": {"datapath": "packet", "transport_port": 51830, "mode": "aggregate"},
                "paths": [
                    {"name": "att", "interface": "eth0", "monthly_cap_gb": 5.0, "tier": 1},
                    {"name": "tmo", "interface": "eth1", "monthly_cap_gb": 9.0, "tier": 1},
                ],
            }
        )
    )


class _Transport:
    def __init__(self) -> None:
        self.totals: dict[int, tuple[int, int]] = {}

    def link_bytes(self):
        return dict(self.totals)


class _BrokenTransport:
    def link_bytes(self):
        raise OSError("transport went away")


def _wired(tmp_path):
    a = _agent(tmp_path)
    a._transport_ids["att"] = 0
    a._transport_ids["tmo"] = 1
    t = _Transport()
    a._transport = t
    return a, t


def _file_usage(tmp_path) -> dict[str, float]:
    legs = json.loads((tmp_path / "usage.json").read_text())["legs"]
    return {name: entry["usage_gb"] for name, entry in legs.items()}


def _leg(name: str):
    from zippie.config import parse_config

    cfg = parse_config(
        {
            "agent": {"private_key": "cGtleQ=="},
            "home": {
                "endpoint": "home.example:51900",
                "server_public_key": "c2VydmVy",
                "address_cidr": "192.0.2.10/24",
                "ports": [51900],
            },
            "paths": [{"name": name, "interface": "eth0"}],
        }
    )
    return PathRuntime(name=name, config=cfg.paths[0])


class _Clock:
    def __init__(self, t: float = 1000.0) -> None:
        self.t = t

    def __call__(self) -> float:
        return self.t


class _Day:
    """A wall calendar the test moves by hand (#842)."""

    def __init__(self, day: date) -> None:
        self.day = day

    def __call__(self) -> date:
        return self.day


def _freeze(agent, day: date):
    """Give the agent's usage store a calendar and a clock the test controls.

    A boundary now needs a date that has held, so a test that expects a roll
    cannot leave the agent on the real clocks: the hold would take minutes."""
    from zippie.store import UsageStore as _UsageStore

    day_state = _Day(day)
    agent.usage_ledger.store = _UsageStore(agent.config.state_dir, clock=_Clock(), today=day_state)
    return day_state


def _trusted_agent(a) -> None:
    """Hold the agent's current date across the trust window (#842)."""
    a.roll_usage_period()
    a.usage_ledger.store._clock.t += DATE_TRUST_HOLD_S + 1.0
    for _ in range(DATE_TRUST_MIN_CHECKS):
        a.roll_usage_period()


def _hold(ledger, clock) -> None:
    """Hold the ledger's fixed date across the trust window (#842).

    The store's period bookkeeping - the kept count a departed link leaves
    behind - only forms on a trusted roll, so a test that wants it has to
    hold the date first, exactly as the router does."""
    ledger.roll([], billing_days={})
    clock.t += DATE_TRUST_HOLD_S + 1.0
    for _ in range(DATE_TRUST_MIN_CHECKS):
        ledger.roll([], billing_days={})


# ------------------------------------------- characterization: the agent --


def test_agent_accrues_deltas_not_absolutes(tmp_path):
    a, t = _wired(tmp_path)
    t.totals = {0: (2_000_000_000, 0), 1: (0, 0)}
    a.accumulate_usage()
    assert [p.usage_gb for p in a.paths] == [0.0, 0.0], "first sight only baselines"

    t.totals = {0: (2_250_000_000, 250_000_000), 1: (0, 1_000_000_000)}
    a.accumulate_usage()
    assert a.paths[0].usage_gb == pytest.approx(0.5)
    assert a.paths[1].usage_gb == pytest.approx(1.0)


def test_agent_drops_a_negative_delta_and_rebaselines(tmp_path):
    a, t = _wired(tmp_path)
    t.totals = {0: (1_000_000_000, 0)}
    a.accumulate_usage()
    t.totals = {0: (3_000_000_000, 0)}
    a.accumulate_usage()
    t.totals = {0: (5_000_000, 0)}  # transport restarted under the agent
    a.accumulate_usage()
    assert a.paths[0].usage_gb == pytest.approx(2.0), "a reset refunded or erased usage"
    t.totals = {0: (105_000_000, 0)}
    a.accumulate_usage()
    assert a.paths[0].usage_gb == pytest.approx(2.1)


def test_agent_skips_a_leg_with_no_pid_or_no_counter(tmp_path):
    a, t = _wired(tmp_path)
    del a._transport_ids["tmo"]
    t.totals = {0: (0, 0)}
    a.accumulate_usage()
    t.totals = {0: (1_000_000_000, 0), 1: (9_000_000_000, 0)}
    a.accumulate_usage()
    assert a.paths[0].usage_gb == pytest.approx(1.0)
    assert a.paths[1].usage_gb == 0.0


def test_agent_tolerates_no_transport_and_a_failing_one(tmp_path):
    a = _agent(tmp_path)
    a.accumulate_usage()
    a._transport = _BrokenTransport()
    a._transport_ids["att"] = 0
    a.accumulate_usage()
    assert [p.usage_gb for p in a.paths] == [0.0, 0.0]


def test_agent_load_restores_usage_and_applies_overrides(tmp_path):
    a = _agent(tmp_path)
    _freeze(a, date(2026, 8, 3))
    a.paths[0].usage_gb = 3.25
    a.paths[1].usage_gb = 1.5
    _trusted_agent(a)
    a.save_usage_state(force=True)
    LegStore(tmp_path).update("att", {"monthly_cap_gb": 15.0})

    b = _agent(tmp_path)
    _freeze(b, date(2026, 8, 20))
    _trusted_agent(b)
    b.load_usage_state()
    assert [p.usage_gb for p in b.paths] == [3.25, 1.5]
    assert b.paths[0].config.monthly_cap_gb == 15.0, "load no longer applies overrides"
    assert b.paths[0].usage_period_start, "load did not publish the period onto the path"


def test_agent_load_rolls_a_period_that_ended_while_powered_off(tmp_path):
    (tmp_path / "usage.json").write_text(
        json.dumps(
            {
                "version": 2,
                "legs": {"att": {"usage_gb": 4.0, "period_start": "2020-01-01"}},
            }
        )
    )
    a = _agent(tmp_path)
    _freeze(a, date(2026, 8, 3))
    _trusted_agent(a)
    a.load_usage_state()
    assert a.paths[0].usage_gb == 0.0
    assert a.paths[0].previous_usage_gb == pytest.approx(4.0)
    assert a.paths[0].usage_period_start > "2020-01-01"


def test_agent_roll_inside_the_period_keeps_accrued_usage(tmp_path):
    a, t = _wired(tmp_path)
    a.load_usage_state()
    t.totals = {0: (0, 0)}
    a.accumulate_usage()
    t.totals = {0: (2_000_000_000, 0)}
    a.accumulate_usage()
    a.roll_usage_period()
    assert a.paths[0].usage_gb == pytest.approx(2.0), "a no-op roll reassigned usage"


def test_agent_flush_is_rate_limited_and_force_overrides_it(tmp_path):
    a = _agent(tmp_path)
    a.paths[0].usage_gb = 1.0
    a.save_usage_state()
    assert _file_usage(tmp_path)["att"] == 1.0, "the first write was suppressed"

    a.paths[0].usage_gb = 2.0
    a.save_usage_state()
    assert _file_usage(tmp_path)["att"] == 1.0, "a second write inside the interval landed"

    a.save_usage_state(force=True)
    assert _file_usage(tmp_path)["att"] == 2.0, "a forced write was rate-limited"


# ---------------------------------------------- the ledger, through its seam --


def _ledger(tmp_path, clock=None, day=date(2026, 8, 10)):
    from zippie.usage_ledger import UsageLedger

    store = UsageStore(tmp_path, clock=clock or _Clock(), today=lambda: day)
    return UsageLedger(store)


def test_ledger_accrues_from_the_in_memory_counters(tmp_path):
    from zippie.usage_ledger import MemoryLinkCounters

    ledger = _ledger(tmp_path)
    paths = [_leg("att")]
    counters = MemoryLinkCounters({"att": (500_000_000, 500_000_000)})
    assert ledger.accumulate(paths, counters, now=10.0) == {}
    assert paths[0].tx_bytes == 500_000_000
    assert paths[0].rx_bytes == 500_000_000
    counters.totals["att"] = (1_000_000_000, 1_500_000_000)
    assert ledger.accumulate(paths, counters, now=11.0) == {"att": 1_500_000_000}
    assert paths[0].usage_gb == pytest.approx(1.5)
    assert paths[0].tx_bytes == 1_000_000_000
    assert paths[0].rx_bytes == 1_500_000_000
    # Throughput from the same deltas, split by direction.
    assert paths[0].tx_bps == pytest.approx(500_000_000 * 8.0)
    assert paths[0].rx_bps == pytest.approx(1_000_000_000 * 8.0)


def test_ledger_drops_a_negative_delta(tmp_path):
    from zippie.usage_ledger import MemoryLinkCounters

    ledger = _ledger(tmp_path)
    paths = [_leg("att")]
    counters = MemoryLinkCounters({"att": (3_000_000_000, 0)})
    ledger.accumulate(paths, counters, now=1.0)
    counters.totals["att"] = (1_000, 0)
    assert ledger.accumulate(paths, counters, now=2.0) == {}
    assert paths[0].usage_gb == 0.0
    counters.totals["att"] = (1_000_001_000, 0)
    ledger.accumulate(paths, counters, now=3.0)
    assert paths[0].usage_gb == pytest.approx(1.0)


def test_ledger_unavailable_counters_change_nothing(tmp_path):
    from zippie.usage_ledger import MemoryLinkCounters

    ledger = _ledger(tmp_path)
    paths = [_leg("att")]
    assert ledger.accumulate(paths, MemoryLinkCounters(None), now=1.0) == {}
    assert paths[0].usage_gb == 0.0 and paths[0].tx_bps is None


def test_ledger_rate_needs_a_measurable_span(tmp_path):
    from zippie.usage_ledger import MemoryLinkCounters

    ledger = _ledger(tmp_path)
    paths = [_leg("att")]
    counters = MemoryLinkCounters({"att": (0, 0)})
    ledger.accumulate(paths, counters, now=5.0)
    counters.totals["att"] = (5_000_000, 0)
    ledger.accumulate(paths, counters, now=5.01)
    assert paths[0].tx_bps is None, "a near-zero span produced a rate"


def test_ledger_roll_reports_only_legs_that_changed(tmp_path):
    (tmp_path / "usage.json").write_text(
        json.dumps({"version": 2, "legs": {"att": {"usage_gb": 4.0, "period_start": "2026-07-01"}}})
    )
    day = _Day(date(2026, 7, 20))
    clock = _Clock()
    from zippie.usage_ledger import UsageLedger

    ledger = UsageLedger(UsageStore(tmp_path, clock=clock, today=day))
    paths = [_leg("att"), _leg("tmo")]
    ledger.load(paths, billing_days={})
    assert paths[0].usage_gb == pytest.approx(4.0)
    assert ledger.roll(paths, billing_days={}) == ()

    # August arrives and holds, the date and the running time moving together
    # (#842); the boundary fires once the ledger trusts the calendar.
    day.day = date(2026, 8, 2)
    rolled = ()
    for _ in range(DATE_TRUST_MIN_CHECKS + 1):
        clock.t += DATE_TRUST_HOLD_S / DATE_TRUST_MIN_CHECKS + 0.1
        rolled = ledger.roll(paths, billing_days={})
    assert rolled == ("att",)
    assert paths[0].usage_gb == 0.0
    assert paths[0].previous_usage_gb == pytest.approx(4.0)
    assert paths[0].usage_period_start == "2026-08-01"


def test_ledger_save_is_rate_limited_by_the_injected_clock(tmp_path):
    clock = _Clock()
    ledger = _ledger(tmp_path, clock=clock)
    paths = [_leg("att")]
    paths[0].usage_gb = 1.0
    assert ledger.save(paths) is True
    paths[0].usage_gb = 2.0
    assert ledger.save(paths) is False
    clock.t += 61.0
    assert ledger.save(paths) is True
    paths[0].usage_gb = 3.0
    assert ledger.save(paths, force=True) is True
    assert _file_usage(tmp_path) == {"att": 3.0}


def test_transport_adapter_maps_pids_to_leg_names():
    from zippie.usage_ledger import TransportLinkCounters

    t = _Transport()
    t.totals = {0: (1, 2), 7: (3, 4)}
    assert TransportLinkCounters(t, {"att": 0, "tmo": 1, "x": 7}).read() == {
        "att": (1, 2),
        "x": (3, 4),
    }
    assert TransportLinkCounters(None, {"att": 0}).read() is None
    assert TransportLinkCounters(_BrokenTransport(), {"att": 0}).read() is None


# ------------------------------------------- a link that comes and goes (#843) --


def test_a_link_that_leaves_and_comes_back_keeps_its_count_across_a_restart(tmp_path):
    from zippie.usage_ledger import MemoryLinkCounters

    clock = _Clock()
    ledger = _ledger(tmp_path, clock=clock)
    att = _leg("att")
    counters = MemoryLinkCounters({"att": (0, 0)})
    ledger.accumulate([att], counters, now=1.0)
    counters.totals["att"] = (4_000_000_000, 0)
    ledger.accumulate([att], counters, now=2.0)
    assert att.usage_gb == pytest.approx(4.0)
    # The date holds - which is what lets the store's bookkeeping anchor the
    # count (#842) - and the tick's roll with the leg present, in the order
    # the agent runs it, is the roll that anchors it.
    _hold(ledger, clock)
    ledger.roll([att], billing_days={})
    assert ledger.save([att], force=True) is True

    # The link leaves. Nothing about it is in the paths any more, and the
    # flush that follows must still carry its count.
    ledger.roll([], billing_days={})
    counters.totals = {}
    ledger.accumulate([], counters, now=3.0)
    assert ledger.save([], force=True) is True
    assert _file_usage(tmp_path) == {"att": 4.0}, "the flush dropped a departed link's count"

    # The agent restarts, and the link is still away when it loads.
    reborn = _ledger(tmp_path)
    reborn.load([], billing_days={})

    # It comes back. Its counter starts high, with bytes that were already
    # counted; the first reading must re-baseline, not add.
    back = _leg("att")
    assert reborn.roll([back], billing_days={}) == ()
    assert back.usage_gb == pytest.approx(4.0), "a restart lost the departed link's count"
    counters.totals = {"att": (5_000_000_000, 0)}
    assert reborn.accumulate([back], counters, now=4.0) == {}
    assert back.usage_gb == pytest.approx(4.0), "the return counted the first reading twice"


def test_a_return_does_not_count_the_bytes_of_the_first_reading_twice(tmp_path):
    from zippie.usage_ledger import MemoryLinkCounters

    ledger = _ledger(tmp_path)
    att = _leg("att")
    counters = MemoryLinkCounters({"att": (0, 0)})
    ledger.accumulate([att], counters, now=1.0)
    counters.totals["att"] = (5_000_000_000, 0)
    ledger.accumulate([att], counters, now=2.0)
    assert att.usage_gb == pytest.approx(5.0)

    # The link leaves and comes back with its counter reading higher than any
    # mark the ledger held: the first reading starts high, and the bytes in it
    # must not land on the count a second time.
    ledger.roll([], billing_days={})
    counters.totals = {}
    ledger.accumulate([], counters, now=3.0)
    counters.totals = {"att": (6_000_000_000, 0)}
    assert ledger.accumulate([att], counters, now=4.0) == {}
    assert att.usage_gb == pytest.approx(5.0), "the return added the first reading's bytes again"


def test_after_a_thousand_links_come_and_go_the_marks_hold_only_what_is_there(tmp_path):
    from zippie.usage_ledger import MemoryLinkCounters

    ledger = _ledger(tmp_path)
    counters = MemoryLinkCounters({})
    for i in range(1000):
        name = f"phone{i}"
        p = _leg(name)
        counters.totals = {name: (10_000_000, 0)}
        ledger.accumulate([p], counters, now=float(i))
        counters.totals = {}
        ledger.accumulate([], counters, now=float(i) + 0.5)

    att = _leg("att")
    counters.totals = {"att": (0, 0)}
    ledger.accumulate([att], counters, now=2000.0)
    assert set(ledger._marks) == {"att"}, (
        f"the delta marks held {len(ledger._marks)} links for 1000 that came and went"
    )
    assert set(ledger._rate_at) == {"att"}
    assert set(ledger._tx_at) == {"att"}
    assert set(ledger._rx_at) == {"att"}


@pytest.mark.parametrize("trusted", [True, False], ids=["date held", "date not held yet"])
def test_a_link_that_leaves_right_after_it_moved_bytes_keeps_all_of_them(tmp_path, trusted):
    """The agent rolls, then counts, then saves. A link gone before the next roll
    leaves with bytes that no roll has seen."""
    clock = _Clock()
    ledger = _ledger(tmp_path, clock=clock)
    phone, counters = _leg("phone"), MemoryLinkCounters({"phone": (0, 0)})
    if trusted:
        _hold(ledger, clock)
    ledger.roll([phone], billing_days={})
    ledger.accumulate([phone], counters, now=1.0)
    counters.totals = {"phone": (1_500_000_000, 0)}
    ledger.accumulate([phone], counters, now=2.0)

    ledger.roll([], billing_days={})
    ledger.accumulate([], counters, now=3.0)
    assert ledger.save([], force=True) is True
    assert _file_usage(tmp_path) == {"phone": 1.5}

    back = _leg("phone")
    ledger.roll([back], billing_days={})
    assert back.usage_gb == pytest.approx(1.5)


def test_a_link_that_is_counted_before_it_is_rolled_still_gets_its_count_back(tmp_path):
    """A tick that fails before its roll still counts."""
    clock = _Clock()
    ledger = _ledger(tmp_path, clock=clock)
    phone, counters = _leg("phone"), MemoryLinkCounters({"phone": (0, 0)})
    ledger.accumulate([phone], counters, now=1.0)
    counters.totals = {"phone": (4_000_000_000, 0)}
    ledger.accumulate([phone], counters, now=2.0)
    _hold(ledger, clock)
    ledger.roll([phone], billing_days={})
    ledger.roll([], billing_days={})

    back = _leg("phone")
    ledger.accumulate([back], counters, now=3.0)
    ledger.roll([back], billing_days={})
    assert back.usage_gb == pytest.approx(4.0)


def test_a_count_left_behind_before_the_date_was_trusted_also_ends(tmp_path):
    clock, day = _Clock(), _Day(date(2026, 7, 20))
    ledger = UsageLedger(UsageStore(tmp_path, clock=clock, today=day))
    phone, counters = _leg("phone"), MemoryLinkCounters({"phone": (0, 0)})
    ledger.accumulate([phone], counters, now=1.0)
    counters.totals = {"phone": (1_000_000_000, 0)}
    ledger.accumulate([phone], counters, now=2.0)
    _hold(ledger, clock)
    assert ledger.store.periods["phone"].period_start == "2026-07-01"
    day.day = date(2026, 9, 5)
    _hold(ledger, clock)
    assert ledger.store.periods == {}


def test_a_link_that_leaves_during_the_hold_keeps_the_split_of_the_month(tmp_path):
    """The router restarts while the link is away, and the link returns later."""
    clock, day = _Clock(), _Day(date(2026, 7, 31))
    ledger = UsageLedger(UsageStore(tmp_path, clock=clock, today=day))
    phone, counters = _leg("phone"), MemoryLinkCounters({"phone": (0, 0)})
    ledger.accumulate([phone], counters, now=1.0)
    counters.totals = {"phone": (4_000_000_000, 0)}
    ledger.accumulate([phone], counters, now=2.0)
    _hold(ledger, clock)
    ledger.roll([phone], billing_days={})
    ledger.accumulate([phone], counters, now=2.5)
    day.day = date(2026, 8, 1)
    ledger.roll([phone], billing_days={})
    counters.totals = {"phone": (5_000_000_000, 0)}
    ledger.accumulate([phone], counters, now=3.0)
    ledger.save([], force=True)

    ledger = UsageLedger(UsageStore(tmp_path, clock=clock, today=day))
    ledger.load([], billing_days={})
    _hold(ledger, clock)
    back = _leg("phone")
    ledger.roll([back], billing_days={})
    assert (back.usage_gb, back.previous_usage_gb) == (pytest.approx(1.0), pytest.approx(4.0))
