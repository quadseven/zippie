"""One slow keepalive must not throw a quiet leg out of the bond (#697).

MEASURED 2026-12-22. The router shed its two phone legs 22 times in about two
and a half minutes while the bond was almost idle. Its own series shows single
slow round trips among normal ones - 264, 253, 210 and 513 ms on a leg whose
neighboring samples read 53 to 85 ms - beside a satellite leg at 46 to 51 ms.
The tail rises to one sample at once, and the shed rule judged the tail alone,
so one sample was enough.

Bufferbloat (#81) is the case the rule exists for, and its slow answers keep
coming. So a leg is shed on several slow ANSWERS inside a short window.
"""

from __future__ import annotations

import pytest

from tools.impairment import PolicyController
from zippie import policy as bond_policy
from zippie.config import parse_config
from zippie.models import PathConfig, PathMatch, PathRuntime, PathState, PolicyConfig

# The slow round trips and the range around them are the series on #697. The
# spacing is not in the series: 22 sheds over two legs in about 150 s is one
# per leg every 27 passes or so, and 20 is closer together than that.
MEASURED_SPIKES = (264.0, 253.0, 210.0, 513.0)
NORMAL = (53.0, 61.0, 85.0, 58.0, 72.0)
SPIKE_EVERY = 20
PHONE = [
    MEASURED_SPIKES[i // SPIKE_EVERY]
    if i % SPIKE_EVERY == SPIKE_EVERY // 2
    else NORMAL[i % len(NORMAL)]
    for i in range(SPIKE_EVERY * len(MEASURED_SPIKES))
]
# Every spike lands on a pass where the satellite's tail reads 46 ms, the low
# end of its range, which is where a phone's answer looks worst.
SATELLITE = [(48.0, 51.0, 46.0, 47.0)[i % 4] for i in range(len(PHONE))]

# Bufferbloat that lasts: the measured #81 profile, as recorded in
# test_bufferbloat_leg_is_shed.py, for 30 s. Its slow answers are the five of
# 370 ms and more; the first is on pass 3.
BLOATED = [
    *(83.0, 93.0, 54.0, 370.0, 73.0, 148.0, 54.0, 402.0, 62.0, 524.0),
    *(71.0, 148.0, 58.0, 407.0, 66.0, 93.0, 54.0, 370.0, 73.0, 148.0),
] * 3
FIRST_SLOW = 3


def _leg(name: str) -> PathRuntime:
    return PathRuntime(
        name=name,
        config=PathConfig(name=name, match=PathMatch(type="interface", interface=name)),
        interface=name,
        state=PathState.UP,
        loss_pct=0.0,
    )


def _pass(legs: list[PathRuntime], samples: list[float], policy: PolicyConfig) -> None:
    """One control pass in the agent's order: fold every leg, then judge once."""
    for i, leg in enumerate(legs):
        leg.rtt_ms = samples[i]
        bond_policy.update_rtt_ewma(leg, policy)
        bond_policy.update_rtt_tail(leg, policy)
    bond_policy.update_shed_state(legs, policy)


def _verdicts(samples: list[float], policy: PolicyConfig) -> list[bool]:
    """The phone leg's verdict after each pass, beside the satellite leg."""
    phone, satellite = _leg("phone"), _leg("satellite")
    seen = []
    for i, sample in enumerate(samples):
        _pass([phone, satellite], [sample, SATELLITE[i % len(SATELLITE)]], policy)
        assert not satellite.shed_for_latency
        seen.append(phone.shed_for_latency)
    return seen


def _sheds(verdicts: list[bool]) -> int:
    return sum(shed and not (i > 0 and verdicts[i - 1]) for i, shed in enumerate(verdicts))


# ------------------------------------------------------------ the policy seam
def test_the_measured_sequence_sheds_nothing() -> None:
    assert _sheds(_verdicts(PHONE, PolicyConfig())) == 0


def test_the_measured_sequence_really_trips_the_single_answer_rule() -> None:
    """Guard on the premise: with one answer as evidence, which is the rule as
    it was, 264, 253 and 513 ms each shed the leg. The bar is 5 times the best
    tail, 5 x 46 = 230 ms, so 210 ms never did."""
    assert _sheds(_verdicts(PHONE, PolicyConfig(shed_slow_probes=1))) == 3


def test_sustained_bloat_is_shed_once_within_seconds() -> None:
    policy = PolicyConfig()
    verdicts = _verdicts(BLOATED, policy)
    assert _sheds(verdicts) == 1
    assert verdicts[-1], "the leg is still bloated and must still be out"
    # #697 asks for "a few seconds". The third slow answer of the #81 profile
    # comes 6 passes after the first, which is 3 s at the default probe.
    assert (verdicts.index(True) - FIRST_SLOW) * policy.probe_interval_ms == 3000


@pytest.mark.parametrize(("quiet_between", "expected"), [(4, 1), (5, 0)])
def test_the_window_edge(quiet_between: int, expected: int) -> None:
    """Three slow answers in 12 passes. With 4 normal answers between them the
    third lands on pass 11 of the window and sheds; with 5 it lands on pass 13,
    when the first has aged out."""
    policy = PolicyConfig(shed_slow_probes=3, shed_window_passes=12)
    quiet = [60.0] * quiet_between
    samples = [*quiet, 300.0, *quiet, 300.0, *quiet, 300.0]
    assert _sheds(_verdicts(samples, policy)) == expected


def test_a_cached_answer_counts_once() -> None:
    """The transport reports its last answer until the next one arrives, so one
    slow answer can be read on several passes. A new answer with the same round
    trip is new evidence."""
    policy = PolicyConfig(shed_slow_probes=3, shed_window_passes=12)
    phone, satellite = _leg("phone"), _leg("satellite")
    for _ in range(4):
        _pass([phone, satellite], [60.0, 48.0], policy)

    answers = ((1, 513.0), (1, 513.0), (1, 513.0), (2, 60.0), (3, 513.0), (4, 60.0), (5, 513.0))
    verdicts = []
    for probe, rtt in answers:
        phone.rtt_probe_id = probe
        _pass([phone, satellite], [rtt, 48.0], policy)
        verdicts.append(phone.shed_for_latency)
    # Answers 1, 3 and 5 are slow, so the leg is shed on 5 and not before.
    assert verdicts == [False] * 6 + [True]


def test_a_distant_leg_is_not_shed_by_one_slow_answer() -> None:
    """The #82 shape: 266 ms beside a satellite leg is past the cross-leg bar on
    every answer, yet normal for that leg. Those answers are not evidence, so
    one stray answer on top of them is still only one."""
    assert _sheds(_verdicts([266.0] * 12 + [513.0] + [266.0] * 12, PolicyConfig())) == 0


def test_a_leg_that_blinks_down_keeps_its_slow_answers() -> None:
    """Severe bloat pushes the average over failover_rtt_ms, and the leg reads
    DOWN for a pass. That must not hide the slow answers around it."""
    policy = PolicyConfig(shed_slow_probes=3, shed_window_passes=12)
    phone, satellite = _leg("phone"), _leg("satellite")
    for sample in (60.0, 60.0, 300.0, 60.0, 60.0, 300.0):
        _pass([phone, satellite], [sample, 48.0], policy)
    phone.state = PathState.DOWN
    _pass([phone, satellite], [60.0, 48.0], policy)
    phone.state = PathState.UP
    for sample in (60.0, 60.0):
        _pass([phone, satellite], [sample, 48.0], policy)
        assert not phone.shed_for_latency, "no slow answer since it came back"
    _pass([phone, satellite], [300.0, 48.0], policy)
    assert phone.shed_for_latency


def test_rejoin_does_not_wait_for_the_evidence_to_age_out() -> None:
    """Re-entry is the tail against the rejoin bar and nothing else. With a
    window of 1000 passes all the evidence is still held, and the leg returns
    on the pass its tail clears the bar."""
    policy = PolicyConfig(shed_window_passes=1000)
    phone, satellite = _leg("phone"), _leg("satellite")
    for sample in BLOATED:
        _pass([phone, satellite], [sample, 48.0], policy)
    assert phone.shed_for_latency
    # The rejoin rule as documented on update_shed_state: under the ratio times
    # recovery_margin of the best tail, or under the absolute floor.
    bar = max(48.0 * policy.bufferbloat_shed_ratio * policy.recovery_margin, policy.degraded_rtt_ms)
    for _ in range(40):
        _pass([phone, satellite], [60.0, 48.0], policy)
        if not phone.shed_for_latency:
            break
        assert phone.rtt_tail_ms > bar
    assert not phone.shed_for_latency


# ------------------------------------------------------------ the policy fields
def _config(policy: dict[str, object]) -> PolicyConfig:
    return parse_config(
        {
            "agent": {"private_key": "cGtleQ=="},
            "home": {
                "endpoint": "home.example:51900",
                "server_public_key": "c2VydmVy",
                "address_cidr": "192.0.2.10/24",
                "ports": [51900],
            },
            "policy": policy,
            "paths": [{"name": "phone", "interface": "wlan0"}],
        }
    ).policy


def test_defaults_and_config_loader() -> None:
    default = _config({})
    assert (default.shed_slow_probes, default.shed_window_passes) == (3, 12)
    assert (PolicyConfig().shed_slow_probes, PolicyConfig().shed_window_passes) == (3, 12)
    tuned = _config({"shed_slow_probes": 4, "shed_window_passes": 20})
    assert (tuned.shed_slow_probes, tuned.shed_window_passes) == (4, 20)


@pytest.mark.parametrize(
    ("probes", "window", "slow_run_needed"),
    [
        # Zero and below: one answer is the least evidence there is.
        (0, 12, 1),
        (-5, 12, 1),
        # A window too short for the count is widened to fit it, so a typo
        # neither lowers the count nor makes shedding impossible.
        (3, 0, 3),
        (3, -1, 3),
        (3, 1, 3),
    ],
)
def test_out_of_range_settings_clamp(probes: int, window: int, slow_run_needed: int) -> None:
    policy = PolicyConfig(shed_slow_probes=probes, shed_window_passes=window)
    verdicts = _verdicts([60.0] * 4 + [390.0] * slow_run_needed, policy)
    assert verdicts.index(True) == 4 + slow_run_needed - 1


# ------------------------------------------------- the agent control-pass seam
class _Transport:
    """The transport facts the control pass reads. `link_rtt_ms` keeps the last
    answer and `link_reply_id` names the probe it belongs to, as Transport's do."""

    def __init__(self) -> None:
        self.rtt: dict[int, float] = {}
        self.reply: dict[int, int] = {}
        self.healthy: dict[int, bool] = {}
        self.probes = 0

    def answer(self, rtt: dict[int, float]) -> None:
        self.probes += 1
        self.rtt.update(rtt)
        self.reply.update(dict.fromkeys(rtt, self.probes))

    def add_link(self, link) -> bool:
        self.healthy[link.path_id] = True
        return True

    def remove_link(self, pid: int) -> None:
        self.healthy.pop(pid, None)

    def set_link_weight(self, pid: int, weight: int) -> None:
        pass

    def set_link_health(self, pid: int, healthy: bool) -> None:
        self.healthy[pid] = healthy

    def send_keepalives(self) -> None:
        pass

    def link_rx_age_s(self, pid: int) -> float:
        return 0.1

    def link_rtt_ms(self, pid: int) -> float | None:
        return self.rtt.get(pid)

    def link_reply_id(self, pid: int) -> int | None:
        return self.reply.get(pid)

    def link_loss_pct(self, pid: int) -> float:
        return 0.0


def _agent_verdicts(tmp_path, samples: list[float], *, passes_per_answer: int = 1) -> list[bool]:
    """Drive the real probe, policy and transport sync, and read the verdict
    where it acts: the health flag of the phone's transport link."""
    transport = _Transport()
    control = PolicyController(
        transport,
        ["phone", "satellite"],
        [("127.0.0.1", 51900), ("127.0.0.1", 51901)],
        shed_ratio=PolicyConfig().bufferbloat_shed_ratio,
        state_dir=str(tmp_path),
    )
    control.pass_once()  # adopts the links; ids follow config order
    seen = []
    for i, sample in enumerate(samples):
        transport.answer({0: sample, 1: SATELLITE[i % len(SATELLITE)]})
        for _ in range(passes_per_answer):
            control.pass_once()
            assert transport.healthy[1]
            seen.append(not transport.healthy[0])
    return seen


def test_the_agent_control_pass_sheds_nothing_on_the_measured_sequence(tmp_path) -> None:
    assert _sheds(_agent_verdicts(tmp_path, PHONE)) == 0


def test_the_agent_control_pass_sheds_sustained_bloat_once(tmp_path) -> None:
    verdicts = _agent_verdicts(tmp_path, BLOATED)
    assert _sheds(verdicts) == 1
    assert verdicts[-1]


def test_an_idle_bond_rereading_one_slow_answer_sheds_nothing(tmp_path) -> None:
    """Idle legs are probed every 2 s and judged every 0.5 s (the PolicyConfig
    defaults), so each answer is read on four passes."""
    policy = PolicyConfig()
    reads = policy.idle_probe_interval_ms // policy.probe_interval_ms
    assert reads == 4
    assert _sheds(_agent_verdicts(tmp_path, PHONE, passes_per_answer=reads)) == 0
