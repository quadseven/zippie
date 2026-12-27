"""A small packet that arrived does not wait for older bulk on a slower leg."""

from __future__ import annotations

from zippie.datapath import Frame, Reassembler
from zippie.home_transport import HomeTransportConfig, build_home_transport
from zippie.transport import Transport

LIMIT = 250


def _reassembler(limit=LIMIT):
    now = [1000.0]
    r = Reassembler(reorder_deadline_ms=250, overtake_max_bytes=limit, _clock=lambda: now[0])
    return r, now


def _push(r, seq, payload):
    return r.push(Frame(seq=seq, path_id=0, payload=payload, flags=0, epoch=1))


def test_a_small_packet_does_not_wait_and_is_handed_up_once():
    r, _ = _reassembler()
    small, bulk = b"s" * LIMIT, b"b" * (LIMIT + 1)
    _push(r, 0, b"first")
    assert _push(r, 2, small) == [small]
    assert _push(r, 3, bulk) == [], "bulk keeps its order"
    assert _push(r, 1, b"gap") == [b"gap", bulk]
    assert _push(r, 2, small) == [], "a second copy of the small packet"
    assert (r.stats.delivered, r.stats.overtaken) == (4, 1)
    assert r.stats.delivered_bytes == len(b"first") + len(small) + len(b"gap") + len(bulk)


def test_the_gap_in_front_of_it_is_still_given_up_at_the_deadline():
    r, now = _reassembler()
    _push(r, 0, b"first")
    _push(r, 2, b"small")
    assert r.tick() == []
    assert r.stats.lost_estimate == 0
    now[0] += 0.25
    assert r.tick() == [], "already handed up"
    assert (r.stats.lost_estimate, len(r._buffer)) == (1, 0)
    assert _push(r, 3, b"next") == [b"next"]


def test_a_limit_of_zero_holds_every_packet():
    r, _ = _reassembler(0)
    _push(r, 0, b"first")
    assert _push(r, 2, b"small") == []
    assert _push(r, 3, b"") == [], "an empty packet is not smaller than nothing"


def test_the_gap_is_still_asked_for():
    t = Transport(("127.0.0.1", 0), overtake_max_bytes=LIMIT, epoch=1)
    try:
        for seq in (0, 2):
            t._on_link_data(Frame(seq, 0, b"x", 0, 1).pack(), 0)
        assert 1 in t.nacks._pending
    finally:
        t.close()


def test_home_passes_the_limit_on():
    t = build_home_transport(
        HomeTransportConfig(local_addr=("127.0.0.1", 0), overtake_max_bytes=77)
    )
    try:
        assert t.reassembler.overtake_max_bytes == 77
    finally:
        t.close()
