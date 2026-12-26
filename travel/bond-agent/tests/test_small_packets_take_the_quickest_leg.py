"""Small packets go on the leg that answers first, not on the heaviest one."""

from __future__ import annotations

import pytest

from zippie.classify import Classifier, ClassifierConfig
from zippie.datapath import LegReading, PathState, Scheduler, SendMode, quickest_leg
from zippie.transport import Transport


def _three_legs():
    s = Scheduler()
    s.add_path(PathState(1, "a", weight=40))
    s.add_path(PathState(2, "b", weight=64))
    s.add_path(PathState(3, "c", weight=80))
    return s


def test_small_packets_take_the_quickest_leg():
    s = _three_legs()
    s.set_quickest(1)
    assert s.select(SendMode.DUPLICATE) == [1, 3], "the quickest, and the heaviest of the rest"
    assert s.select(SendMode.SINGLE) == [1]


@pytest.mark.parametrize("known", [False, True])
def test_the_heaviest_leg_is_chosen_without_a_quickest_one_that_carries(known):
    s = _three_legs()
    if known:
        s.add_path(PathState(4, "d", weight=8))
        s.set_quickest(1)
        s.set_weight(1, 0)
    assert s.select(SendMode.DUPLICATE) == [3, 2]
    assert s.select(SendMode.SINGLE) == [3]


def test_without_duplication_a_small_packet_is_not_spread():
    """The home end: it duplicates nothing."""
    c = Classifier(ClassifierConfig(duplicate_enabled=False, duplicate_max_bytes=250))
    assert c.mode_for(250, paths_available=3, quickest_known=True) is SendMode.SINGLE
    assert c.mode_for(251, paths_available=3, quickest_known=True) is SendMode.SPRAY
    assert c.mode_for(250, paths_available=3) is SendMode.SPRAY, "none known: as before"


@pytest.mark.parametrize(
    ("legs", "want"),
    [
        pytest.param([], None, id="nothing known"),
        pytest.param([(1, 79, 0, None), (2, 100, 0, None)], 1, id="clearly quicker"),
        pytest.param([(1, 81, 0, None), (2, 100, 0, None)], 2, id="only a little quicker"),
        pytest.param([(1, 200, 0, 0), (2, 20, 2.6, 0)], 1, id="the old one fell silent"),
        pytest.param([(1, 200, 0, 0), (2, 20, 0, 10.1)], 1, id="the old one loses probes"),
        pytest.param([(1, 200, 9, 0), (2, 20, 9, 0)], 2, id="every leg is as quiet"),
        pytest.param([(1, 200, 0, 30), (2, 20, 0, 30)], None, id="every leg loses probes"),
    ],
)
def test_the_choice_is_steady_and_heard(legs, want):
    readings = [LegReading(i, rtt, 1000.0 - ago, loss) for i, rtt, ago, loss in legs]
    assert quickest_leg(2, readings) == want


@pytest.mark.parametrize(
    ("usual_gap_s", "ago", "want"),
    [
        pytest.param(0.02, 0.3, 2, id="busy leg, a short pause"),
        pytest.param(0.02, 0.5, 1, id="busy leg, silent"),
        pytest.param(0.5, 1.2, 2, id="heard by probes, one of them lost"),
        pytest.param(0.5, 1.3, 1, id="heard by probes, two of them lost"),
        pytest.param(2.0, 2.4, 2, id="idle bond"),
        pytest.param(2.0, 2.6, 1, id="idle bond, silent"),
        pytest.param(None, 2.4, 2, id="not known yet"),
    ],
)
def test_a_leg_that_is_heard_often_counts_as_silent_sooner(usual_gap_s, ago, want):
    legs = [LegReading(1, 200, 1000.0, 0), LegReading(2, 20, 1000.0 - ago, 0, usual_gap_s)]
    assert quickest_leg(2, legs) == want


def test_a_burst_does_not_hide_how_rarely_a_leg_is_heard():
    now = [1000.0]
    t = Transport(("127.0.0.1", 0), epoch=1, _clock=lambda: now[0])
    try:
        t._credit_leg(1, 100)
        assert t._usual_gap_s(1) is None
        for _ in range(12):
            now[0] += 0.5
            t._credit_leg(1, 100)
        for _ in range(100):
            now[0] += 0.001
            t._credit_leg(1, 100)
        assert t._usual_gap_s(1) == pytest.approx(0.5)
        for _ in range(1100):
            now[0] += 0.01
            t._credit_leg(1, 100)
        assert t._usual_gap_s(1) == pytest.approx(0.01), "the old pause is forgotten"
    finally:
        t.close()


def test_the_transport_names_the_quickest_leg():
    now = [1000.0]
    t = Transport(("127.0.0.1", 0), epoch=1, _clock=lambda: now[0])
    try:
        t.scheduler = _three_legs()
        for path_id, rtt_ms in ((1, 30), (2, 90), (3, 120)):
            t._link_rx[path_id] = now[0]
            t._ka_sent[path_id] = {7: now[0] - rtt_ms / 1000}
            t._note_keepalive_reply(7, path_id)
        now[0] += 1
        t.tick()
        assert t.scheduler.select(SendMode.SINGLE) == [1]
    finally:
        t.close()
