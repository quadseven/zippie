from __future__ import annotations

import logging

import pytest

from zippie.agent import BondAgent
from zippie.config import parse_config
from zippie.models import Datapath, PathState
from zippie.policy import free_leg_is_carrying

# ── helper to capture log lines ─────────────────────────────────────────────


def _capture_warnings(caplog):
    """Return list of warning messages from the agent logger during the test."""
    with caplog.at_level(logging.WARNING, logger="zippie.agent"):
        yield
    return [rec.message for rec in caplog.records if rec.levelname == "WARNING"]


@pytest.fixture
def agent_with_paths(tmp_path):
    cfg = parse_config(
        {
            "agent": {"state_dir": str(tmp_path), "run_dir": str(tmp_path / "run")},
            "home": {
                "endpoint": "home.example",
                "server_public_key": "server-key",
                "persistent_keepalive": 3,
            },
            "policy": {
                "datapath": "packet",
                "mode": "aggregate",
                "probe_interval_ms": 1000,
                "idle_after_s": 60,
                "idle_persistent_keepalive": 25,
            },
            "paths": [
                {"name": "cell", "interface": "eth0", "cost_class": "metered"},
                {"name": "wan", "interface": "eth1", "cost_class": "free"},
            ],
        }
    )
    bond = BondAgent(cfg)
    bond.prepare_dirs()
    bond._resolve_home_ip = lambda: "203.0.113.9"
    for path in bond.paths:
        path.interface = path.config.match.interface
        path.state = PathState.UP
        path.effective_weight = 100
    return bond


# ── tests ───────────────────────────────────────────────────────────────────


def test_metered_while_free_appears_when_free_leg_is_healthy(agent_with_paths, caplog):
    """status JSON lists a metered leg under metered_while_free when a free leg
    is UP, has handshaked and has rx bytes, and the metered leg moved bytes in the pass."""
    with caplog.at_level(logging.WARNING, logger="zippie.agent"):
        for path in agent_with_paths.paths:
            if path.name == "cell":
                path.rx_bytes = 1024  # metered leg has bytes
                path.rx_bps = 8192.0  # and moved some since the last pass
            if path.name == "wan":
                path.rx_bytes = 4096  # free leg has rx bytes, handshaked
                path.never_handshaked = False
                path.state = PathState.UP
        agent_with_paths.apply_policy()
    status = agent_with_paths.status_dict()
    assert "metered_while_free" in status
    # The metered leg (cell) should be listed
    assert "cell" in status["metered_while_free"]


def test_metered_while_free_empty_when_no_free_leg_carrying(agent_with_paths, caplog):
    """The list is empty when no free leg is carrying (free leg down, never
    handshaked, or rx 0), even if metered legs move bytes."""
    # Disable the free leg: set it DOWN, no handshake, rx 0
    for path in agent_with_paths.paths:
        if path.name == "wan":
            path.state = PathState.DOWN
            path.rx_bytes = 0
            path.never_handshaked = True
    with caplog.at_level(logging.WARNING, logger="zippie.agent"):
        agent_with_paths.apply_policy()
    status = agent_with_paths.status_dict()
    assert "metered_while_free" in status
    assert status["metered_while_free"] == []


def test_metered_while_free_warning_logged_once_when_set_changes(
    agent_with_paths, caplog, monkeypatch
):
    """The warning line is logged once when the set of legs changes and not
    again on the next pass with the same set."""
    # Monotonic clock so passes are deterministic
    now = {"value": 100.0}
    monkeypatch.setattr("zippie.agent.time.monotonic", lambda: now["value"])

    # First pass: metered leg carries, free leg is healthy -> warning logged
    # Reset state for deterministic testing
    for path in agent_with_paths.paths:
        if path.name == "cell":
            path.rx_bytes = 1024  # metered leg has bytes
            path.rx_bps = 8192.0  # moved since the last pass
        if path.name == "wan":
            path.rx_bytes = 4096  # free leg has rx bytes, handshaked
            path.never_handshaked = False
            path.state = PathState.UP

    with caplog.at_level(logging.WARNING, logger="zippie.agent"):
        agent_with_paths.apply_policy()
        warnings1 = [
            r
            for r in caplog.records
            if r.levelname == "WARNING" and "metered leg" in r.getMessage()
        ]
        assert len(warnings1) == 1, (
            f"Expected exactly one metered leg warning on first pass, got {len(warnings1)}"
        )

    # Clear caplog records for the next pass
    caplog.clear()

    # Second pass: same set of legs, should NOT log again
    now["value"] += 1
    with caplog.at_level(logging.WARNING, logger="zippie.agent"):
        agent_with_paths.apply_policy()
        warnings2 = [
            r
            for r in caplog.records
            if r.levelname == "WARNING" and "metered leg" in r.getMessage()
        ]
        assert len(warnings2) == 0, (
            f"Expected no additional metered leg warning, got {len(warnings2)}"
        )


def test_metered_while_free_no_warning_when_free_leg_not_carrying(agent_with_paths, caplog):
    """No warning when free leg is not carrying (down, never handshaked, or rx 0),
    even if metered leg moves bytes."""
    # Free leg down, never handshaked, rx 0
    for path in agent_with_paths.paths:
        if path.name == "wan":
            path.state = PathState.DOWN
            path.rx_bytes = 0
            path.never_handshaked = True
        if path.name == "cell":
            path.rx_bytes = 1024  # metered leg still has bytes
            path.rx_bps = 8192.0
    with caplog.at_level(logging.WARNING, logger="zippie.agent"):
        agent_with_paths.apply_policy()
    metered_warnings = [
        r for r in caplog.records if r.levelname == "WARNING" and "metered leg" in r.getMessage()
    ]
    assert len(metered_warnings) == 0, (
        "Expected no metered_while_free warning when free leg is not carrying"
    )


def _counters(monkeypatch, readings):
    """Fake only the sysfs read: `readings` is {iface: (tx_bytes, rx_bytes)}."""
    monkeypatch.setattr(
        "zippie.counters.read_counter",
        lambda iface, field: readings[iface][0 if field == "tx_bytes" else 1],
    )


def test_a_metered_leg_idle_since_the_last_pass_is_not_listed(agent_with_paths, monkeypatch):
    """The byte counters are lifetime totals. A metered leg that carried once and
    then moved nothing has not "moved bytes in the pass"."""
    now = {"value": 100.0}
    agent_with_paths.config.policy.datapath = Datapath.ROUTE
    monkeypatch.setattr("zippie.counters.time.monotonic", lambda: now["value"])
    for path in agent_with_paths.paths:
        path.wg_iface = "wg-" + path.name
    readings = {"wg-cell": (5000, 9000), "wg-wan": (1000, 2000)}
    _counters(monkeypatch, readings)

    def one_pass():
        now["value"] += 1.0
        agent_with_paths.sample_counters()
        for path in agent_with_paths.paths:
            path.state, path.never_handshaked = PathState.UP, False
        agent_with_paths.apply_policy()
        return agent_with_paths.status_dict()["metered_while_free"]

    one_pass()  # first sample: no interval yet
    readings.update({"wg-cell": (6000, 9500), "wg-wan": (1500, 2600)})
    assert one_pass() == ["cell"]  # the metered leg moved bytes in this pass
    readings.update({"wg-wan": (1900, 3300)})  # only the free leg moves now
    assert one_pass() == []


class _Transport:
    """The packet transport's per-link counters: pid -> (tx_bytes, rx_bytes)."""

    def __init__(self):
        self.totals = {1: (5000, 9000), 2: (1000, 2000)}

    def link_bytes(self):
        return dict(self.totals)


def test_packet_mode_rates_from_the_usage_ledger_reach_the_policy(agent_with_paths, monkeypatch):
    """Transport totals prove the free leg; the ledger supplies recent rates."""
    now = {"value": 100.0}
    monkeypatch.setattr("zippie.agent.time.monotonic", lambda: now["value"])
    agent = agent_with_paths
    monkeypatch.setattr(agent, "_packet_datapath_delivering", lambda: False)
    transport = _Transport()
    agent._transport = transport
    agent._transport_ids = {"cell": 1, "wan": 2}

    def one_pass():
        now["value"] += 5.0
        agent.sample_counters()
        for path in agent.paths:
            assert path.wg_iface is None
            path.state, path.never_handshaked = PathState.UP, False
        agent.apply_policy()
        assert free_leg_is_carrying(agent.paths)
        assert (
            next(path for path in agent.paths if path.name == "wan").rx_bytes
            == transport.totals[2][1]
        )
        # status_dict() needs a whole transport; read what the pass recorded.
        listed = sorted(agent._metered_while_free_last)
        # After the pass, as run() does.
        agent.accumulate_usage()
        return listed

    assert one_pass() == []  # no rate yet
    assert agent.paths[1].rx_bytes == 2000
    transport.totals = {1: (6000, 9500), 2: (1500, 2600)}
    one_pass()  # the ledger now holds a rate for both legs
    assert one_pass() == ["cell"]
    # The metered leg stops; one interval later it is no longer listed.
    transport.totals = {1: (6000, 9500), 2: (1900, 3300)}
    one_pass()
    assert one_pass() == []


def test_packet_receive_counters_enable_free_leg_weighting(agent_with_paths):
    """The packet transport's received bytes must prove a free leg to policy."""
    from zippie import policy

    agent = agent_with_paths
    transport = _Transport()
    transport.totals = {1: (10_000, 20_000), 2: (10_000, 30_000)}
    agent._transport_ids = {"cell": 1, "wan": 2}
    agent._transport = transport
    for path in agent.paths:
        path.state = PathState.UP
        path.never_handshaked = False
        path.effective_weight = 100

    # Match run(): policy first, then packet counters are accumulated. The
    # next control pass consumes those counters for the free-leg decision.
    policy.recompute(agent.paths, agent.config.policy)
    agent.accumulate_usage()

    free = next(path for path in agent.paths if path.name == "wan")
    metered = next(path for path in agent.paths if path.name == "cell")
    assert free.rx_bytes == 30_000
    damped = policy.effective_weight(metered, agent.config.policy, free_leg_carrying=True)
    undamped = policy.effective_weight(metered, agent.config.policy)
    assert damped < undamped

    policy.recompute(agent.paths, agent.config.policy)
    assert metered.effective_weight == damped


def test_packet_transport_receive_damps_metered_but_send_only_does_not(
    agent_with_paths, monkeypatch
):
    agent = agent_with_paths
    monkeypatch.setattr(agent, "_packet_datapath_delivering", lambda: False)
    transport = _Transport()
    agent._transport = transport
    agent._transport_ids = {"cell": 1, "wan": 2}
    cell, wan = agent.paths
    for path in agent.paths:
        path.never_handshaked = False

    # Sending alone is no proof of a working free path.
    transport.totals[2] = (1000, 0)
    agent.sample_counters()
    agent.apply_policy()
    undamped = cell.effective_weight
    assert wan.tx_bytes == 1000 and wan.rx_bytes == 0
    assert not free_leg_is_carrying(agent.paths)

    # One received packet proves the path and reduces the metered share.
    transport.totals[2] = (1000, 2000)
    agent.sample_counters()
    agent.apply_policy()
    damped = cell.effective_weight
    assert free_leg_is_carrying(agent.paths)
    assert 0 < damped < undamped
    assert wan.effective_weight > damped

    # Carrying uses lifetime received bytes while the path remains UP.
    agent.sample_counters()
    agent.apply_policy()
    assert cell.effective_weight == damped

    # A removed transport link must not retain its old receive proof.
    del transport.totals[2]
    agent.sample_counters()
    agent.apply_policy()
    assert wan.rx_bytes == 0
    assert not free_leg_is_carrying(agent.paths)
    assert cell.effective_weight > damped


def test_the_history_records_the_verdict_and_not_the_weight(agent_with_paths):
    """Both legs keep their weight; only one has bytes arriving (#369)."""
    agent = agent_with_paths
    transport = _Transport()
    transport.link_rx_age_s = {1: 60.0, 2: 1.0}.get
    agent._transport = transport
    agent._transport_ids = {"cell": 1, "wan": 2}
    agent._transport_links = {1, 2}

    agent.sample_counters()

    legs = agent.series_payload(None)["points"][-1]["paths"]
    assert legs["cell"]["weight"] == legs["wan"]["weight"] == 100
    assert legs["cell"]["contributing"] is False
    assert legs["wan"]["contributing"] is True


def test_the_history_claims_no_verdict_without_a_link_table(agent_with_paths):
    """Route mode has no transport, so nothing was judged: null, not false."""
    agent = agent_with_paths
    agent._transport = None

    agent.sample_counters()

    legs = agent.series_payload(None)["points"][-1]["paths"]
    assert [leg["contributing"] for leg in legs.values()] == [None, None]


def test_a_verdict_that_fails_does_not_take_the_history_point_with_it(agent_with_paths):
    agent = agent_with_paths
    transport = _Transport()

    def broken(pid):
        raise OSError("engine gone")

    transport.link_rx_age_s = broken
    agent._transport = transport
    agent._transport_ids = {"cell": 1, "wan": 2}
    agent._transport_links = {1, 2}

    agent.sample_counters()

    points = agent.series_payload(None)["points"]
    assert len(points) == 1
    assert points[0]["paths"]["wan"]["weight"] == 100
    assert points[0]["paths"]["wan"]["contributing"] is None
