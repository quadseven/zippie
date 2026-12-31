"""The decision when to hold the upload back, played in a loop with a simple link."""

from __future__ import annotations

from collections import deque

import pytest

from zippie import upload_hold as uh

TICK = 0.2


class Link:
    """A first hop of `link` kbit/s with a queue. The upload sends what it may."""

    def __init__(self, link: float, offered: float, extra_ms: float = 0.0) -> None:
        self.link, self.offered, self.extra_ms = link, offered, extra_ms
        self.download, self.share, self.foreign = 200.0, 1.0, False
        self.hotspot: str | None = "one"
        self.answers = True
        self.now, self.queue = 100.0, 0.0
        self.pings: deque[uh.Ping] = deque(maxlen=60)
        self.hold = uh.UploadHold()
        self.log: list[tuple[float, float | None, float, float]] = []

    def run(self, seconds: float) -> Link:
        for _ in range(round(seconds / TICK)):
            limit = self.hold.limit_kbit
            sent = self.offered if limit is None else min(self.offered, limit)
            self.queue = min(max(0.0, self.queue + (sent - self.link) * TICK), self.link * 4)
            delay = 5.0 + self.extra_ms + self.queue / self.link * 1000.0
            self.now += TICK
            self.pings.append(uh.Ping(self.now, delay if self.answers else None))
            # An answer is only seen when it is there.
            seen = tuple(
                p
                if p.answer_ms is None or p.sent_at + p.answer_ms / 1000.0 <= self.now
                else uh.Ping(p.sent_at, None)
                for p in self.pings
            )
            self.hold.step(
                uh.Reading(
                    self.now, self.hotspot, seen, sent, self.download, self.share, self.foreign
                )
            )
            self.log.append((self.now, self.hold.limit_kbit, delay, min(sent, self.link)))
        return self

    def held(self) -> bool:
        return self.hold.limit_kbit is not None


def calm_then_upload(link: float = 10_000.0, offered: float = 60_000.0) -> Link:
    played = Link(link, 300.0).run(5)
    played.offered = offered
    return played


def test_a_calm_link_is_never_held() -> None:
    assert not any(limit for _, limit, _, _ in Link(10_000, 300).run(120).log)


def test_a_fast_upload_on_a_free_link_is_never_held() -> None:
    assert not any(limit for _, limit, _, _ in Link(80_000, 60_000).run(120).log)


def test_a_jam_is_held_within_two_seconds_and_starts_from_the_real_speed() -> None:
    played = calm_then_upload(offered=20_000).run(2)
    first = next(limit for _, limit, _, _ in played.log if limit)
    assert first == pytest.approx(20_000 * uh.CUT)


def test_the_hold_halves_the_slow_time_and_keeps_most_of_the_link() -> None:
    played = calm_then_upload().run(180)
    tail = played.log[-round(160 / TICK) :]
    assert sum(delay > 100 for _, _, delay, _ in tail) < len(tail) / 2
    assert sum(sent for *_, sent in tail) / len(tail) >= 0.7 * played.link


def test_a_long_upload_does_not_become_its_own_rest() -> None:
    played = calm_then_upload().run(300)
    assert played.hold.rest_ms == pytest.approx(5, abs=1)
    assert played.held()


def test_it_lets_go_after_the_upload() -> None:
    played = calm_then_upload().run(20)
    assert played.held()
    played.offered = 300
    assert not played.run(30).held()


def test_slow_without_an_upload_is_not_held() -> None:
    played = Link(10_000, 300).run(5)
    played.extra_ms = 300
    assert not any(limit for _, limit, _, _ in played.run(30).log)


def test_when_it_does_not_help_it_lets_go_and_rests() -> None:
    played = calm_then_upload(link=80_000, offered=20_000)
    played.extra_ms = 300  # slow, but not from our upload
    played.run(45)
    assert played.hold.why == "it did not help"
    at = next(i for i, e in enumerate(played.log) if e[1])
    ended = next(i for i in range(at, len(played.log)) if played.log[i][1] is None)
    assert all(limit is None for _, limit, _, _ in played.log[ended:])


@pytest.mark.parametrize("what", ["silence", "leg", "hotspot", "share", "foreign"])
def test_every_doubt_ends_the_hold_within_six_seconds(what: str) -> None:
    played = calm_then_upload().run(10)
    assert played.held()
    if what == "silence":
        played.answers = False
    elif what == "leg":
        played.hotspot = None
    elif what == "hotspot":
        played.hotspot = "two"
    elif what == "share":
        played.share = 0.5
    else:
        played.foreign = True
    played.log.clear()
    played.run(6)
    assert any(limit is None for _, limit, _, _ in played.log)
    if what != "hotspot":
        assert not played.held()


def test_a_queue_that_is_gone_is_not_remembered() -> None:
    played = calm_then_upload().run(10)
    played.hold.lost()
    assert not played.held()


def test_a_new_start_is_free_and_does_not_hold_before_it_knows_the_rest() -> None:
    played = Link(10_000, 60_000)
    played.queue = 30_000
    assert not any(limit for _, limit, _, _ in played.run(1).log)


def test_open_pings_count_as_slow_before_any_answer_comes() -> None:
    quick = tuple(uh.Ping(i * TICK, 5.0) for i in range(5))
    late = tuple(uh.Ping(1.0 + i * TICK, None) for i in range(8))
    delay = uh.delay_now(quick + late, 2.6)
    assert delay is not None
    assert delay > 200


def test_the_answers_to_a_download_keep_their_room() -> None:
    played = calm_then_upload(link=1_000, offered=20_000)
    played.download = 50_000
    played.run(15)
    assert min(limit for _, limit, _, _ in played.log if limit) == pytest.approx(5_000)


def test_one_slow_ping_is_not_a_jam() -> None:
    played = Link(80_000, 20_000).run(5)
    played.extra_ms = 300
    played.run(TICK * 2)
    played.extra_ms = 0
    assert not any(limit for _, limit, _, _ in played.run(10).log)


def test_the_climb_must_last_three_passes() -> None:
    hold = uh.UploadHold()
    seen: list[float | None] = []
    for i in range(12):
        now = i * TICK
        ms = 5.0 if i < 5 else 100.0
        pings = tuple(uh.Ping(j * TICK - ms / 1000, 5.0 if j < 5 else ms) for j in range(i + 1))
        seen.append(hold.step(uh.Reading(now, "one", pings, 20_000, 200, 1.0)))
    # The median of five is high from the third slow ping on, that is pass 7.
    assert next(i for i, limit in enumerate(seen) if limit) == 9


def test_after_a_useless_hold_a_minute_passes_before_the_next() -> None:
    played = calm_then_upload(link=80_000, offered=20_000)
    played.extra_ms = 300
    played.run(150)
    starts = [
        played.log[i][0]
        for i in range(1, len(played.log))
        if played.log[i][1] and played.log[i - 1][1] is None
    ]
    ends = [
        played.log[i][0]
        for i in range(1, len(played.log))
        if played.log[i][1] is None and played.log[i - 1][1]
    ]
    assert len(starts) == 2
    assert starts[1] - ends[0] >= uh.USELESS_REST_S - TICK


def test_a_five_minute_upload_on_a_bad_link_does_not_become_the_rest() -> None:
    played = calm_then_upload()
    played.extra_ms = 20
    assert played.run(300).hold.rest_ms == pytest.approx(5, abs=1)


def longest_hold(played: Link) -> float:
    longest = run = 0.0
    for _, limit, _, _ in played.log:
        run = run + TICK if limit else 0.0
        longest = max(longest, run)
    return longest


def test_a_way_that_stays_a_little_slower_does_not_keep_the_hold() -> None:
    played = calm_then_upload(link=80_000, offered=20_000)
    played.extra_ms = 150
    played.run(15)
    assert played.held()
    played.extra_ms = 20  # between calm and slow, for good
    played.run(600)
    assert longest_hold(played) <= uh.NO_CALM_S + 15 + 2 * TICK
    assert not played.held()


def test_a_download_that_swings_does_not_restart_the_clock() -> None:
    played = calm_then_upload(link=80_000, offered=20_000)
    played.extra_ms = 145  # slow all the time, and not from the upload
    for i in range(75):
        played.download = 100_000 if i % 2 else 10_000
        played.run(8)
    assert longest_hold(played) <= uh.NO_CALM_S + 2 * TICK


def test_in_between_the_limit_goes_up_slowly() -> None:
    played = calm_then_upload(link=80_000, offered=20_000)
    played.extra_ms = 150
    played.run(8)
    low = played.hold.limit_kbit
    played.extra_ms = 20
    played.run(20)
    assert low is not None
    assert played.hold.limit_kbit is not None
    assert low * 1.2 < played.hold.limit_kbit < low * 1.8


def test_a_long_jam_that_the_hold_does_cure_is_held_to_its_end() -> None:
    assert longest_hold(calm_then_upload().run(300)) > 280
