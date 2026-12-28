"""A download burst into a satellite-like bottleneck: does the home end's
sender lose packets, and what does it do then? (#750 box 4.)

THE MEASURED QUESTION
---------------------
#750's incident: the bond carried 15.5 Mbit/s over a satellite link measured
at 49, and the kernel's default send buffer (212992 bytes) was the only thing
between the sender and that wire. The open box asks for a test at
satellite-like rate, delay and queue that shows whether the home end's sender
loses packets in a burst, and what it does then.

THE INSTRUMENT
--------------
The real Transport, real loopback sockets, one leg whose socket is wrapped in
the deterministic bottleneck (tools/impairment.py): wire rate 49 Mbit/s, one
way delay 250 ms (a ~500 ms round trip, the standing satellite figure), and a
buffer of exactly the kernel default the incident ran with. The transport is
fed a download burst - 1263-byte payloads, the wire size both engines
benchmark - at roughly twice the wire rate, the way a home end fed by a fast
uplink feeds a slow satellite.

WHY THE SENDER IS THE DEFAULT ROLE, NOT home_downstream
-------------------------------------------------------
`_send_on` - the code under test - is shared by both ends. The home role adds
its own no-evidence health rule (`_tick_home_downstream` pulls a leg it has
not heard from), which would pull the leg BEFORE the burst and make the
result unattributable: the pull would be the role's, not the bottleneck's.
The default role starts the leg healthy and lets exactly one thing - the
modelled EAGAIN - pull it.

THE ANSWER, MEASURED 2026-12-28 (this seat, CPython 3.13, loopback)
-------------------------------------------------------------------
Figures from the run this test performs. The bottleneck is deterministic
(no loss arm is set); only the offer's wall-clock pacing wobbles, so the
frame counts below are the run's to the nearest few.

    offered 20000 payloads at ~8000/s (~81 Mbit/s) into
    wire 6125000 B/s (49 Mbit/s), delay 250 ms, buffer 212992 B:

    frames the sender put on the wire:  ~360   (~2% of the burst, the head)
    frames lost at the full buffer:     1      (send_buffer_full == buffer_full)
    payloads discarded by the sender:   ~19640 (~98% of the burst, no_path)
    leg pulled by the first EAGAIN:     yes   (out of the carrying set)

The head is arithmetic, not luck: the wire carries 6125000/1291, about
4740 frames a second, the offer comes at 8000, so the 165-frame buffer
fills in about 50 ms and the first EAGAIN lands there. The rest is the
aftermath, and it dwarfs the fill. The loss is NOT the buffer's frame or
two. One EAGAIN marks the leg
unhealthy ("as if the link had gone" - #750's own words), the scheduler
stops choosing it, and the single-leg sender sheds EVERYTHING behind the
burst head as no_path. A ~98% silent discard, of which the counted send
drop is a rounding error. After the leg is shown alive again (one inbound
frame - `_credit_leg` undoes the demotion), the sender resumes and the
paced tail crosses the wire entire.

This is the answer the box asks for: the sender loses in a burst, and what
it does then is pull the leg and shed. Any mend (part 2 of the ticket's own
one-PR-per-part plan) has to change that aftermath, not the buffer size
alone - a bigger buffer only delays the first EAGAIN by tens of
milliseconds of burst.
"""

from __future__ import annotations

import socket
import time

import pytest

from tools.impairment import Impairer, Impairment
from tools.loopback_throughput import _ImpairingFactory, _Sink
from zippie.datapath import Frame
from zippie.transport import LinkEndpoint, Transport

LOOP = ("127.0.0.1", 0)
# The measured satellite link (#750's Why): 49 Mbit/s carried, one-way delay
# of a ~500 ms round trip, and the kernel's default send buffer of the day.
SAT_RATE_BPS = 49_000_000 // 8
SAT_DELAY_MS = 250.0
SAT_BUFFER_BYTES = 212_992
# The wire size both engines benchmark (tools/loopback_throughput.py).
PAYLOAD = 1263
# Offered at roughly twice the wire rate - the burst a fast home uplink
# hands a slow satellite.
OFFER_PPS = 8000
OFFER_TOTAL = 20_000
BURST_S = OFFER_TOTAL / OFFER_PPS
# The tail offered BELOW the wire rate, after the leg has been shown alive.
RECOVERY_TOTAL = 1_000
RECOVERY_PPS = 1_500
# The transport takes at most RECV_BATCH datagrams off a socket per loop
# pass; at the default 32 the local socket cannot keep up with an 80 Mbit/s
# offer and the experiment would measure the feed, not the sender. Widened
# for this test only (a tuning constant, read at call time).
WIDE_BATCH = 256


@pytest.fixture
def rig(monkeypatch):
    monkeypatch.setattr("zippie.transport.RECV_BATCH", WIDE_BATCH)
    imp = Impairer(
        seed=1,
        plan={
            0: Impairment(
                rate_bytes_s=SAT_RATE_BPS, buffer_bytes=SAT_BUFFER_BYTES, delay_ms=SAT_DELAY_MS
            )
        },
    )
    factory = _ImpairingFactory(imp, ["sat0"])
    t = Transport(LOOP, socket_factory=factory)
    drain = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    drain.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 8 << 20)
    drain.bind(LOOP)
    # device names the leg for the factory (which drops it before the real
    # socket call - no interface exists here, the house-tested behaviour).
    t.add_link(LinkEndpoint(0, "sat0", "sat0", drain.getsockname(), weight=100))
    feed = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    feed.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 8 << 20)
    yield t, imp, feed, drain
    feed.close()
    drain.close()
    t.close()


def _offer(sock, dest, payload, count, pps, transport, imp):
    """Feed `count` payloads at approximately `pps`, driving the loop."""
    sent = 0
    burst = 64
    interval = burst / pps
    next_at = time.monotonic()
    while sent < count:
        for _ in range(min(burst, count - sent)):
            sock.sendto(payload, dest)
            sent += 1
        transport.run_once(0.0)
        imp.pump()
        next_at += interval
        delay = next_at - time.monotonic()
        if delay > 0:
            time.sleep(delay)
        else:
            # Behind schedule (a stalled runner): do NOT catch up. Catching
            # up would offer more frames at once than the buffer holds and
            # fill it by chance - a fluke of the harness, not the sender.
            # Restart the pace from now (next_at = max(next_at, now)).
            next_at = time.monotonic()
    transport.run_once(0.0)
    imp.pump()
    return sent


def _drain_queue(imp):
    """Wait for the wire to hand over everything still held, bounded."""
    deadline = time.monotonic() + 5.0
    while imp.pending(0) and time.monotonic() < deadline:
        time.sleep(0.05)
        imp.pump()


def test_a_burst_into_the_satellite_pulls_the_leg_and_the_sender_sheds(rig):
    t, imp, feed, drain = rig
    # The far end is read as the frames land (the house `_Sink`), so the
    # kernel never holds an un-read queue against the sender: a full receive
    # buffer on a nobody-reading socket is the harness inventing loss.
    sink = _Sink(drain)
    sink.start()
    stats = t.stats_dict()["transport"]
    assert stats["send_buffer_full"] == 0

    payload = b"x" * PAYLOAD
    local = t._local.getsockname()
    _offer(feed, local, payload, OFFER_TOTAL, OFFER_PPS, t, imp)
    _drain_queue(imp)

    imp_c = imp.counters()[0]
    stats = t.stats_dict()["transport"]
    # The burst's own figure, taken BEFORE the recovery adds its 1000: the
    # printed number has to be the burst's, not the test's running total.
    sent_burst = stats["sent"]

    # THE BURST HEAD CROSSED: the sender emitted frames until the buffer
    # filled, and everything it emitted was handed to the far socket.
    assert imp_c["overflowed"] == 0
    assert imp_c["dropped"] == 0
    assert imp_c["passed"] == stats["sent"], (
        "frames the transport counted as sent and frames the wire carried disagree"
    )
    assert stats["sent"] < OFFER_TOTAL // 4, "the whole burst crossed a half-rate wire"

    # CONSERVATION: every payload the transport read took exactly one of the
    # three ways out - the wire (sent), the shed (no_path), the full buffer
    # (send_buffer_full, which is also one EAGAIN). No counter for a frame
    # lost IN THE KERNEL before the transport sees it exists, so the equation
    # is exact only because the rig cannot lose there: a burst is at most
    # RECV_BATCH wide and is drained in the same pass, and the pace above
    # never catches up after a stall, so the receive buffer never holds more
    # than one burst.
    assert sent_burst + stats["send_buffer_full"] + stats["no_path"] == OFFER_TOTAL, (
        "payloads vanished between the feed and the three counted ways out"
    )

    # THE SENDER'S OWN LOSS, in the kernel's own voice: a full send buffer
    # raised EAGAIN, and `_send_on` counted it.
    assert stats["send_buffer_full"] == imp_c["buffer_full"] >= 1

    # WHAT IT DOES THEN, part one: the EAGAIN marks the leg unhealthy, the
    # scheduler stops choosing it, and a single-leg sender discards every
    # payload behind the burst head as no_path. That discard - not the
    # counted buffer drop - is the burst's real loss.
    assert 0 not in t._healthy_path_ids()
    assert stats["no_path"] > OFFER_TOTAL // 2, (
        "the sender kept offering to a leg its own EAGAIN had pulled"
    )

    # WHAT IT DOES THEN, part two: one inbound frame proves the leg
    # (`_credit_leg` undoes the demotion), and the sender resumes.
    leg_addr = t._socks[0].getsockname()
    proof = Frame(seq=10_000, path_id=0, payload=b"proof-of-life", epoch=t._epoch).pack()
    drain.sendto(proof, leg_addr)
    t.run_once(0.0)
    assert 0 in t._healthy_path_ids(), "an inbound frame did not restore the pulled leg"

    before = (stats["no_path"], stats["send_buffer_full"])
    passed_before = imp_c["passed"]
    _offer(feed, local, payload, RECOVERY_TOTAL, RECOVERY_PPS, t, imp)
    _drain_queue(imp)
    time.sleep(0.1)

    imp_c = imp.counters()[0]
    stats = t.stats_dict()["transport"]
    # The paced tail crosses entire: every payload the sender accepted went
    # over the wire and landed; nothing new was dropped or shed.
    assert stats["no_path"] == before[0], "the sender shed payloads below the wire rate too"
    assert stats["send_buffer_full"] == before[1], "the buffer filled again below the wire rate"
    assert imp_c["passed"] == passed_before + RECOVERY_TOTAL
    sink.stop()
    assert sink.packets == imp_c["passed"], "the wire lost frames the buffer never refused"

    # THE FIGURES, printed for the record (pytest -s): the box's evidence is
    # "the test and its figures". The sent figure is the BURST's alone (kept
    # before the recovery offered its 1000); `arrived` is the test's whole
    # run, burst plus recovery, which the sink counted.
    print(
        "\n#750 satellite-bottleneck figures: offered {} at ~{}/s, wire {} B/s "
        "delay {}ms buffer {} B -> burst sent {}, buffer_full {}, "
        "no_path {}, recovery {} offered {} arrived, arrived {}".format(
            OFFER_TOTAL,
            OFFER_PPS,
            SAT_RATE_BPS,
            SAT_DELAY_MS,
            SAT_BUFFER_BYTES,
            sent_burst,
            imp_c["buffer_full"],
            before[0],
            RECOVERY_TOTAL,
            sink.packets - sent_burst,
            sink.packets,
        )
    )
