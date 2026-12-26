"""With one leg carrying, a gap is a loss: ask at once, and ask again (#757).

There is no slower leg to wait for, so the 60 ms wait of #108 buys nothing. The
2 ms and the bound of three requests are the values the design fixes: the sender
answers a sequence at most `RetransmitConfig.max_resends_per_seq` (2) times, and
one more request covers a request that was lost itself.

`travel/datapath-go/zippie/nack_one_leg_test.go` holds the Go engine to the same.
"""

from __future__ import annotations

import pytest

from zippie.retransmit import NackTracker
from zippie.transport import QUICK_NACK_DELAY_MS, Transport

FAST, SLOW = 0, 1


class Bench:
    """A tracker on a clock that counts whole milliseconds."""

    def __init__(self, quick_delay_ms: int | None = 2):
        self.ms = 0
        self.n = NackTracker(
            60, max_delay_ms=150, quick_delay_ms=quick_delay_ms, _clock=lambda: self.ms / 1000
        )
        self.n.resolve(1, FAST)
        self.ms += round(NackTracker.LEG_QUIET_S * 1000) + 1  # the stream is no longer new

    def lose(self, seq: int) -> None:
        """The frame after `seq` arrives on the fast leg, and `seq` does not."""
        self.n.resolve(seq + 1, FAST)
        self.n.note_gap([seq])

    def run(self, ms: int) -> list[tuple[int, int]]:
        """Step the clock; return (ms from now, sequence) for each request."""
        asked = []
        for step in range(1, ms + 1):
            self.ms += 1
            asked += [(step, seq) for seq in self.n.due()]
        return asked

    def teach(self, first_seq: int, took_ms: int) -> None:
        """Forty losses, each answered `took_ms` after the first request."""
        for seq in range(first_seq, first_seq + 80, 2):
            self.lose(seq)
            self.run(2 + took_ms)
            self.n.resolve(seq)


@pytest.fixture
def bench():
    return Bench()


def test_one_carrying_leg_asks_at_once(bench):
    bench.lose(11)
    assert bench.run(5) == [(2, 11)]


def test_a_new_stream_keeps_the_wait(bench):
    """A slower leg may not have been heard yet."""
    bench.n.reset_stream()
    bench.lose(11)
    assert bench.run(100) == [(60, 11)]


def test_two_carrying_legs_keep_the_wait_and_ask_once(bench):
    bench.n.resolve(12, SLOW)
    bench.lose(11)
    assert bench.run(900) == [(60, 11)]
    assert bench.n.stats.repeated == 0


def test_a_quiet_leg_stops_counting_and_counts_again_at_once(bench):
    bench.n.resolve(10, SLOW)
    bench.lose(11)
    bench.run(60)  # the first look at both legs starts their clocks
    bench.n.resolve(11)
    bench.run(round(NackTracker.LEG_QUIET_S * 1000) + 1)
    bench.lose(13)
    assert bench.run(2) == [(2, 13)]

    bench.n.resolve(15, SLOW)
    bench.lose(16)
    assert (2, 16) not in bench.run(5)


def test_an_unanswered_request_is_repeated_with_a_bound(bench):
    bench.teach(100, took_ms=50)
    bench.lose(300)
    asked = bench.run(1000)
    assert [seq for _, seq in asked] == [300, 300, 300]
    first, second, third = (ms for ms, _ in asked)
    assert first == 2
    # Answers take 50 ms: not before one can arrive, not half as long again after.
    assert 50 < second - first <= 75
    assert 50 < third - second <= 75
    assert (bench.n.stats.nacks_sent, bench.n.stats.repeated) == (41, 2)
    assert bench.n.stats.as_dict()["repeated"] == 2


def test_the_repeat_follows_a_slower_answer(bench):
    """The link's queue fills. Repeating before an ordinary answer can arrive
    would buy every resend twice."""
    bench.teach(100, took_ms=50)
    bench.teach(200, took_ms=120)
    bench.lose(300)
    assert bench.run(120) == [(2, 300)]


def test_the_stream_moving_on_ends_the_repeats(bench):
    bench.lose(11)
    assert bench.run(2) == [(2, 11)]
    bench.n.forget_before(13)
    assert bench.run(1000) == []


def test_without_the_switch_nothing_changes():
    bench = Bench(quick_delay_ms=None)
    bench.lose(11)
    assert bench.run(1000) == [(60, 11)]


def test_the_transport_switches_it_on():
    transport = Transport(("127.0.0.1", 0))
    try:
        assert transport.nacks.quick_delay_s == QUICK_NACK_DELAY_MS / 1000 == 0.002
    finally:
        transport.close()
