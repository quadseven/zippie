"""The plumbing, tested without a network.

Sockets are injected, so these assert on what was actually sent where -- which
link a packet went out on, which link a retransmit avoided, whether a dead link
stopped the loop. The failure modes here are the ones that strand a vehicle, so
they get named tests rather than being left to integration.
"""

from __future__ import annotations

import socket

import pytest

from zippie.classify import ClassifierConfig
from zippie.datapath import FLAG_KEEPALIVE, FLAG_KEEPALIVE_REPLY, Frame
from zippie.transport import FLAG_NACK, FLAG_RETRANSMIT, LinkEndpoint, Transport


# Linux-only constant; the socket here is a fake, so its Linux value (25)
# stands in on macOS, as tests/test_isp_name.py does.
SO_BINDTODEVICE = getattr(socket, "SO_BINDTODEVICE", 25)


class FakeSocket:
    """Records sends; can be told to fail, the way a dying link does."""

    def __init__(self, device=None, bind=None):
        self.device = device
        self.bind = bind
        self.sent: list[tuple[bytes, tuple]] = []
        self.fail = False
        self.closed = False
        self._inbox: list[tuple[bytes, tuple]] = []
        self.options: list[tuple[int, int, bytes]] = []

    def sendto(self, data, addr):
        if self.fail:
            raise OSError(101, "Network is unreachable")
        self.sent.append((data, addr))
        return len(data)

    def recvfrom(self, _n):
        if not self._inbox:
            raise BlockingIOError()
        return self._inbox.pop(0)

    def deliver(self, data, addr=("192.0.2.9", 51900)):
        self._inbox.append((data, addr))

    def setblocking(self, _):
        pass

    def setsockopt(self, level, option, value):
        self.options.append((level, option, value))

    def close(self):
        self.closed = True

    def fileno(self):
        return -1

    def getsockname(self):
        return self.bind or ("127.0.0.1", 0)


def _factory(created):
    def make(device=None, bind=None):
        s = FakeSocket(device, bind)
        if device:
            s.setsockopt(socket.SOL_SOCKET, SO_BINDTODEVICE, device.encode() + b"\0")
        created.append(s)
        return s

    return make


class _Clock:
    def __init__(self):
        self.t = 100.0

    def __call__(self):
        return self.t

    def advance(self, s):
        self.t += s


def _transport(created=None, **kw):
    created = created if created is not None else []
    t = Transport(
        ("127.0.0.1", 51820), socket_factory=_factory(created), selector_factory=_FakeSelector, **kw
    )
    return t, created


class _FakeSelector:
    def __init__(self):
        self.registered = {}

    def register(self, fileobj, _events, data):
        self.registered[id(fileobj)] = (fileobj, data)

    def unregister(self, fileobj):
        self.registered.pop(id(fileobj), None)

    def select(self, _timeout=0):
        out = []
        for fileobj, data in list(self.registered.values()):
            if getattr(fileobj, "_inbox", None):
                out.append((_Key(fileobj, data), 1))
        return out

    def close(self):
        self.registered.clear()


class _Key:
    def __init__(self, fileobj, data):
        self.fileobj = fileobj
        self.data = data


class TestLinkMembership:
    def test_each_link_binds_to_its_own_device(self):
        """Without SO_BINDTODEVICE every 'path' leaves via whichever link wins
        the default route -- N sockets, one actual path, and a bond that only
        looks like one."""
        t, created = _transport()
        t.add_link(LinkEndpoint(0, "starlink", "eth1", ("192.0.2.9", 51900)))
        t.add_link(LinkEndpoint(1, "lte", "wwan0", ("192.0.2.9", 51901)))
        devices = [s.device for s in created if s.device]
        assert devices == ["eth1", "wwan0"]
        assert [s.options for s in created if s.device] == [
            [(socket.SOL_SOCKET, SO_BINDTODEVICE, b"eth1\0")],
            [(socket.SOL_SOCKET, SO_BINDTODEVICE, b"wwan0\0")],
        ]

    def test_a_link_that_cannot_bind_is_skipped_not_fatal(self):
        """An unplugged dongle must not stop the bond from running."""

        def boom(device=None, bind=None):
            if device == "wwan0":
                raise OSError(19, "No such device")
            return FakeSocket(device, bind)

        t = Transport(("127.0.0.1", 51820), socket_factory=boom, selector_factory=_FakeSelector)
        t.add_link(LinkEndpoint(0, "lte", "wwan0", ("192.0.2.9", 51901)))
        assert len(t.scheduler.healthy_paths) == 0
        t.close()

    def test_links_can_be_added_and_removed_mid_stream(self):
        t, _ = _transport()
        t.add_link(LinkEndpoint(0, "a", None, ("192.0.2.9", 1)))
        t.send_payload(b"x" * 40)
        t.add_link(LinkEndpoint(1, "b", None, ("192.0.2.9", 2)))
        t.send_payload(b"x" * 40)
        t.remove_link(0)
        t.send_payload(b"x" * 40)
        assert len(t.scheduler.healthy_paths) == 1

    def test_removing_a_link_closes_its_socket(self):
        t, created = _transport()
        t.add_link(LinkEndpoint(0, "a", "eth1", ("192.0.2.9", 1)))
        sock = [s for s in created if s.device == "eth1"][0]
        t.remove_link(0)
        assert sock.closed, "leaking a socket per removed link would exhaust fds"


class TestSending:
    def test_wireguard_keepalive_is_single_and_not_client_payload(self):
        t, _ = _transport()
        t.add_link(LinkEndpoint(0, "a", None, ("192.0.2.9", 1)))
        t.add_link(LinkEndpoint(1, "b", None, ("192.0.2.9", 2)))

        keepalive = b"\x04\x00\x00\x00" + bytes(28)
        assert t.send_payload(keepalive) == 1
        assert t.stats_dict()["client_payload_bytes"] == 0
        assert t.stats_dict()["classifier"]["overhead"] == 1

    def test_real_packet_wakes_an_idle_transport_immediately(self):
        clock = _Clock()
        t, _ = _transport(_clock=clock)
        t.add_link(LinkEndpoint(0, "a", None, ("192.0.2.9", 1)))
        clock.advance(61.0)
        assert t.client_idle_for_s() == pytest.approx(61.0)

        data = b"\x04\x00\x00\x00" + bytes(28) + b"client payload"
        t.send_payload(data)

        assert t.client_idle_for_s() == pytest.approx(0.0)
        assert t.stats_dict()["client_payload_bytes"] == len(b"client payload")

    def test_unsent_packet_wakes_the_bond_but_is_not_reported_as_carried(self):
        clock = _Clock()
        t, _ = _transport(_clock=clock)
        clock.advance(61.0)
        data = b"\x04\x00\x00\x00" + bytes(28) + b"client payload"

        assert t.send_payload(data) == 0

        assert t.client_idle_for_s() == 0.0
        assert t.stats_dict()["client_payload_bytes"] == 0

    def test_small_packets_are_duplicated_across_every_link(self):
        t, _ = _transport()
        t.add_link(LinkEndpoint(0, "a", None, ("192.0.2.9", 1)))
        t.add_link(LinkEndpoint(1, "b", None, ("192.0.2.9", 2)))
        assert t.send_payload(b"voice") == 2

    def test_bulk_packets_go_out_once(self):
        t, _ = _transport()
        t.add_link(LinkEndpoint(0, "a", None, ("192.0.2.9", 1)))
        t.add_link(LinkEndpoint(1, "b", None, ("192.0.2.9", 2)))
        assert t.send_payload(b"x" * 1400) == 1

    def test_a_failing_link_is_marked_unhealthy_and_the_send_continues(self):
        """A link dying mid-flight is the NORMAL case. It must not raise, and
        the scheduler must stop choosing it."""
        t, created = _transport()
        t.add_link(LinkEndpoint(0, "dying", None, ("192.0.2.9", 1)))
        t.add_link(LinkEndpoint(1, "good", None, ("192.0.2.9", 2)))
        created[1].fail = True  # index 0 is the local socket

        sent = t.send_payload(b"voice")
        assert sent == 1, "the healthy link must still carry the packet"
        assert t.stats.send_errors == 1
        assert [p.path_id for p in t.scheduler.healthy_paths] == [1]

    def test_no_healthy_link_is_counted_not_raised(self):
        t, _ = _transport()
        t.add_link(LinkEndpoint(0, "a", None, ("192.0.2.9", 1)))
        t.set_link_health(0, False)
        assert t.send_payload(b"x") == 0
        assert t.stats.no_path == 1


class TestReceiving:
    def test_malformed_input_is_dropped_not_delivered(self):
        """Bytes straight off the internet. Garbage must never reach WireGuard."""
        t, _ = _transport()
        assert t._on_link_data(b"not a zippie frame") == []
        assert t.stats.malformed == 1

    def test_a_valid_frame_is_delivered(self):
        t, _ = _transport()
        wire = Frame(seq=0, path_id=0, payload=b"inner").pack()
        assert t._on_link_data(wire) == [b"inner"]

    def test_duplicate_copies_are_delivered_once(self):
        t, _ = _transport()
        wire = Frame(seq=0, path_id=0, payload=b"inner").pack()
        assert t._on_link_data(wire) == [b"inner"]
        assert t._on_link_data(Frame(seq=0, path_id=1, payload=b"inner").pack()) == []


class TestRetransmit:
    def test_a_nack_is_answered_on_a_different_link(self):
        """Resending down the link that just dropped it turns one loss into
        three -- the whole point of tracking which link to avoid."""
        clock = _Clock()
        t, created = _transport(_clock=clock)
        t.add_link(LinkEndpoint(0, "a", None, ("192.0.2.9", 1)))
        t.add_link(LinkEndpoint(1, "b", None, ("192.0.2.9", 2)))

        # Force a single copy so we know which link it went out on.
        t.classifier.config = ClassifierConfig(duplicate_enabled=False)
        t.send_payload(b"x" * 1400)
        seq = Frame.unpack(created[1].sent[0][0] if created[1].sent else created[2].sent[0][0]).seq
        used = 0 if created[1].sent else 1
        before = [len(created[1].sent), len(created[2].sent)]

        t._on_link_data(Frame(seq=seq, path_id=0, payload=b"", flags=FLAG_NACK).pack())

        after = [len(created[1].sent), len(created[2].sent)]
        other = 1 - used
        assert after[other] > before[other], "the resend must use the OTHER link"
        assert t.stats.nacks_received == 1

    def test_a_nack_for_an_unknown_sequence_is_harmless(self):
        t, _ = _transport()
        t.add_link(LinkEndpoint(0, "a", None, ("192.0.2.9", 1)))
        t._on_link_data(Frame(seq=999999, path_id=0, payload=b"", flags=FLAG_NACK).pack())
        assert t.stats.nacks_received == 1  # counted, not crashed

    def test_send_nack_uses_active_path_id_and_preserves_dead_path_remote(self):
        """A NACK sent over backup path 1 must carry path_id=1 so a roaming
        home transport roams and credits path 1 without hijacking path 0."""
        travel_primary_addr = ("198.51.100.1", 40000)
        travel_backup_addr = ("203.0.113.2", 50001)
        home_addr = ("198.51.100.10", 51931)

        travel, travel_socks = _transport()
        travel.add_link(LinkEndpoint(0, "wan0", None, home_addr))
        travel.add_link(LinkEndpoint(1, "wan1", None, home_addr))
        travel.set_link_health(0, False)

        travel._send_nack(42)

        assert len(travel_socks[1].sent) == 0
        assert len(travel_socks[2].sent) == 1
        wire, dest = travel_socks[2].sent[0]
        assert dest == home_addr
        nack_frame = Frame.unpack(wire)
        assert nack_frame.seq == 42
        assert nack_frame.path_id == 1
        assert nack_frame.payload == b""
        assert nack_frame.flags == FLAG_NACK
        assert nack_frame.epoch == travel._epoch

        home, home_socks = _transport(roam=True, wg_peer=("127.0.0.1", 51900))
        home.add_link(LinkEndpoint(0, "wan", None, travel_primary_addr, 100, listen=home_addr))
        home.set_link_health(0, False)
        home_sock = next(s for s in home_socks if s.bind == home_addr)

        home_sock.deliver(wire, addr=travel_backup_addr)
        home.run_once()

        assert home._links[0].remote == travel_primary_addr
        assert [p.path_id for p in home.scheduler.healthy_paths] == [1]
        assert home._links[1].remote == travel_backup_addr
        assert home.stats.nacks_received == 1
        travel.close()
        home.close()

    def test_send_nack_repacks_with_fallback_path_id_after_send_error(self):
        """When sending a NACK on path 0 fails with OSError, the fallback send
        on path 1 must repack the frame with path_id=1."""
        home_addr = ("198.51.100.10", 51931)
        travel, travel_socks = _transport()
        travel.add_link(LinkEndpoint(0, "wan0", None, home_addr))
        travel.add_link(LinkEndpoint(1, "wan1", None, home_addr))
        travel_socks[1].fail = True

        travel._send_nack(77)

        assert len(travel_socks[1].sent) == 0
        assert len(travel_socks[2].sent) == 1
        wire, dest = travel_socks[2].sent[0]
        assert dest == home_addr
        nack_frame = Frame.unpack(wire)
        assert nack_frame.seq == 77
        assert nack_frame.path_id == 1
        assert nack_frame.payload == b""
        assert nack_frame.flags == FLAG_NACK
        assert nack_frame.epoch == travel._epoch
        travel.close()

    def test_send_nack_skips_packing_when_no_paths_are_healthy(self, monkeypatch):
        home_addr = ("198.51.100.10", 51931)
        travel, travel_socks = _transport()
        travel.add_link(LinkEndpoint(0, "wan0", None, home_addr))
        travel.set_link_health(0, False)

        pack_calls = []
        orig_pack = travel._pack

        def spy_pack(frame):
            pack_calls.append(frame)
            return orig_pack(frame)

        monkeypatch.setattr(travel, "_pack", spy_pack)
        travel._send_nack(99)

        assert pack_calls == []
        assert travel_socks[1].sent == []
        travel.close()


class TestLoopResilience:
    def test_the_loop_survives_an_exception(self):
        """A crash in the packet loop strands the vehicle. It must log and
        keep going, not propagate."""
        t, _ = _transport()
        calls = {"n": 0}

        def explode(timeout=0.05):
            calls["n"] += 1
            if calls["n"] == 1:
                raise RuntimeError("boom")
            t.stop()

        t.run_once = explode
        t.run()  # must return rather than raise
        assert calls["n"] == 2, "the loop must continue past the exception"

    def test_close_releases_every_socket(self):
        t, created = _transport()
        t.add_link(LinkEndpoint(0, "a", "eth1", ("192.0.2.9", 1)))
        t.add_link(LinkEndpoint(1, "b", "wwan0", ("192.0.2.9", 2)))
        t.close()
        assert all(s.closed for s in created)


class TestEndToEndThroughTheLoop:
    def test_a_wireguard_datagram_crosses_and_comes_back(self):
        """The full round trip through the real send/receive paths."""
        t, created = _transport()
        t.add_link(LinkEndpoint(0, "a", None, ("192.0.2.9", 1)))
        t.add_link(LinkEndpoint(1, "b", None, ("192.0.2.9", 2)))
        local = created[0]

        # WireGuard sends us a datagram on the loopback port.
        local.deliver(b"encrypted-payload", ("127.0.0.1", 51821))
        t.run_once()

        on_wire = [d for s in created[1:] for d, _a in s.sent]
        assert on_wire, "the payload must have gone out on at least one link"
        assert Frame.unpack(on_wire[0]).payload == b"encrypted-payload"

        # The far end replies; it must be handed back to WireGuard's address.
        created[1].deliver(Frame(seq=0, path_id=0, payload=b"reply").pack())
        t.run_once()
        assert (b"reply", ("127.0.0.1", 51821)) in local.sent

    def test_stats_report_every_layer(self):
        t, _ = _transport()
        t.add_link(LinkEndpoint(0, "a", None, ("192.0.2.9", 1)))
        t.send_payload(b"x" * 40)
        s = t.stats_dict()
        for key in ("transport", "reassembly", "retransmit", "nacks", "classifier"):
            assert key in s, f"{key} stats missing -- the console needs all of them"
        assert s["links"] == 1


class TestPerLinkKeepalives:
    """Packet mode's ONLY honest liveness signal.

    Route mode judges a leg by pinging through that leg's own wg tunnel. Packet
    mode has no per-leg tunnel, and the obvious substitute - ping the physical
    interface - sits BENEATH the failure: on 2026-07-27 both tunnels sat at
    zero bytes received while the physical links answered normally, every path
    was promoted, and the default route went into a black hole. These tests pin
    the replacement: evidence that a frame came BACK over the specific leg.
    """

    def _ka(self, t, created, *, count=2):
        for i in range(count):
            t.add_link(LinkEndpoint(i, f"leg{i}", f"dev{i}", ("192.0.2.9", 51902)))
        return [s for s in created if s.device]

    @staticmethod
    def _probe(sock, nth=-1):
        """The identifier the nth keepalive on this leg actually went out with.

        Probes carry their own id since #107 - answering with a hardcoded seq
        would be answering a probe that was never sent, and the RTT would go
        unrecorded exactly as an unmatched reply should.
        """
        sent = [Frame.unpack(d) for d, _ in sock.sent]
        return [f for f in sent if f is not None and f.is_keepalive][nth].seq

    def test_a_keepalive_goes_out_on_every_link(self):
        t, created = _transport()
        socks = self._ka(t, created)
        t.send_keepalives()
        assert all(len(s.sent) == 1 for s in socks), "a leg was left unprobed"
        for s in socks:
            assert Frame.unpack(s.sent[0][0]).is_keepalive

    def test_unhealthy_links_are_still_probed(self):
        """Otherwise 'unhealthy' is ABSORBING: a leg demoted once could never
        produce the evidence needed to come back, and a bond that cannot
        recover a recovered link is not a bond."""
        t, created = _transport()
        socks = self._ka(t, created)
        t.set_link_health(1, False)
        t.send_keepalives()
        assert len(socks[1].sent) == 1, "dead leg never got a chance to recover"

    def test_a_request_is_answered_on_the_same_leg(self):
        """Replying over whichever link the scheduler likes would measure THAT
        link, and prove nothing about the leg being probed."""
        t, created = _transport()
        socks = self._ka(t, created)
        req = Frame(seq=7, path_id=0, payload=b"", flags=FLAG_KEEPALIVE).pack()
        socks[1].deliver(req)
        t.run_once()
        assert len(socks[1].sent) == 1, "answer did not come back on leg 1"
        assert not socks[0].sent, "answer leaked onto another leg"
        reply = Frame.unpack(socks[1].sent[0][0])
        assert reply.is_keepalive and reply.is_keepalive_reply

    def test_a_reply_is_not_answered_again(self):
        """Both ends run this same class. Answering an answer is an infinite
        exchange between two routers over a metered LTE link."""
        t, created = _transport()
        socks = self._ka(t, created)
        rep = Frame(
            seq=7, path_id=0, payload=b"", flags=FLAG_KEEPALIVE | FLAG_KEEPALIVE_REPLY
        ).pack()
        socks[0].deliver(rep)
        t.run_once()
        assert not socks[0].sent, "reply triggered a reply"

    def test_an_answered_keepalive_yields_that_leg_s_rtt(self):
        clock = _Clock()
        t, created = _transport(_clock=clock)
        socks = self._ka(t, created)
        t.send_keepalives()
        clock.advance(0.042)
        socks[1].deliver(
            Frame(
                seq=self._probe(socks[1]),
                path_id=1,
                payload=b"",
                flags=FLAG_KEEPALIVE | FLAG_KEEPALIVE_REPLY,
            ).pack()
        )
        t.run_once()
        assert t.link_rtt_ms(1) == pytest.approx(42.0, abs=0.5)
        assert t.link_rtt_ms(0) is None, "unanswered leg reported an RTT"

    def test_rtt_measures_the_probe_that_was_answered(self):
        """A leg answering 2 s late reports 2 s, not one probe interval.

        Was `test_rtt_measures_the_first_probe_not_the_last`, and the rename is
        the point. Timing the FIRST outstanding probe was how the old code got
        this right, and it is also how it got #107 wrong - a DROPPED probe left
        the clock running and the next reply was charged the gap. Now the reply
        names its own probe, so answering the first one late still reports the
        full 2 s while a dropped first probe no longer poisons the second."""
        clock = _Clock()
        t, created = _transport(_clock=clock)
        socks = self._ka(t, created)
        t.send_keepalives()
        first = self._probe(socks[0])
        clock.advance(1.0)
        t.send_keepalives()
        clock.advance(1.0)
        socks[0].deliver(
            Frame(
                seq=first, path_id=0, payload=b"", flags=FLAG_KEEPALIVE | FLAG_KEEPALIVE_REPLY
            ).pack()
        )
        t.run_once()
        assert t.link_rtt_ms(0) == pytest.approx(2000.0, abs=1.0)

    def test_ordinary_data_also_proves_the_leg(self):
        """On a busy bond real traffic is the more common proof. Judging
        liveness on keepalives alone would call a leg dead while it carried."""
        clock = _Clock()
        t, created = _transport(_clock=clock)
        socks = self._ka(t, created)
        clock.advance(30.0)
        socks[1].deliver(Frame(seq=1, path_id=1, payload=b"hello").pack())
        t.run_once()
        assert t.link_rx_age_s(1) == pytest.approx(0.0, abs=0.01)
        assert t.link_rx_age_s(0) == pytest.approx(30.0, abs=0.01)

    def test_a_new_link_does_not_read_as_stale(self):
        """An unseeded clock reads as 'silent since the epoch', which would
        evict a leg on the tick before its first keepalive is answered."""
        clock = _Clock()
        t, created = _transport(_clock=clock)
        self._ka(t, created, count=1)
        assert t.link_rx_age_s(0) == pytest.approx(0.0, abs=0.01)

    def test_keepalives_never_reach_wireguard(self):
        t, created = _transport()
        socks = self._ka(t, created)
        local = next(s for s in created if not s.device)
        before = len(local.sent)
        socks[0].deliver(
            Frame(seq=0, path_id=0, payload=b"", flags=FLAG_KEEPALIVE | FLAG_KEEPALIVE_REPLY).pack()
        )
        t.run_once()
        assert len(local.sent) == before, "a keepalive was delivered as tunnel data"

    def test_removing_a_link_forgets_its_liveness(self):
        """A path_id is reused when a leg is re-added; a stale RTT would make a
        brand-new leg look already-proven."""
        clock = _Clock()
        t, created = _transport(_clock=clock)
        socks = self._ka(t, created, count=1)
        t.send_keepalives()
        socks[0].deliver(
            Frame(
                seq=self._probe(socks[0]),
                path_id=0,
                payload=b"",
                flags=FLAG_KEEPALIVE | FLAG_KEEPALIVE_REPLY,
            ).pack()
        )
        t.run_once()
        assert t.link_rtt_ms(0) is not None
        t.remove_link(0)
        assert t.link_rtt_ms(0) is None
        assert t.link_rx_age_s(0) is None

    def test_three_idle_metered_legs_emit_only_12_18_mb_per_day(self):
        """Exercise the actual frame/scheduler paths, not the cost formula."""
        clock = _Clock()
        clock.t = 0.0
        t, created = _transport(_clock=clock)
        socks = self._ka(t, created, count=3)

        for second in range(100):
            clock.t = float(second)
            if second % 2 == 0:
                t.send_keepalives()
                for path_id, sock in enumerate(socks):
                    request = Frame.unpack(sock.sent[-1][0])
                    sock.deliver(
                        Frame(
                            seq=request.seq,
                            path_id=path_id,
                            payload=b"",
                            flags=FLAG_KEEPALIVE | FLAG_KEEPALIVE_REPLY,
                        ).pack()
                    )
                t.run_once()
            if second % 25 == 0:
                keepalive = b"\x04\x00\x00\x00" + bytes(28)
                assert t.send_payload(keepalive) == 1

        # link_bytes is the console/accounting seam, so it must already include
        # the IPv4/UDP cost instead of requiring a second hidden adjustment.
        billed_bytes = sum(tx + rx for tx, rx in t.link_bytes().values())
        projected_mb_day = billed_bytes / 100 * 86400 / 1_000_000
        assert round(projected_mb_day, 2) == 12.18
        assert projected_mb_day < 100


class TestReceivingRestoresHealth:
    """A link demoted by one send error must be able to come back.

    `_send_on` marks a link unhealthy on any OSError, and on the HOME side
    nothing ever marks it back - only the travel agent drives set_link_health,
    from probes against its own legs. So a single transient failure left home
    unable to send data for the rest of the process's life.

    It hid because keepalive replies bypass the scheduler and go out through
    `_send_on` directly. Captured at home 2026-08-02: every 17-byte keepalive
    answered, every 165-byte data frame silently dropped, while the wg server
    was visibly replying on loopback. Both ends looked alive and nothing moved.
    """

    def _wired(self):
        t, created = _transport(roam=True, wg_peer=("127.0.0.1", 51900))
        t.add_link(
            LinkEndpoint(0, "wan", None, ("192.0.2.9", 51902), 100, listen=("0.0.0.0", 51931))  # noqa: S104 - no socket is opened here
        )
        return t, next(s for s in created if s.bind == ("0.0.0.0", 51931))

    def test_a_send_error_demotes_the_link(self):
        """The existing behaviour, pinned so the recovery test means something."""
        t, sock = self._wired()
        sock.fail = True
        t.send_payload(b"payload")
        assert 0 not in [x.path_id for x in t.scheduler.healthy_paths]

    def test_receiving_brings_it_back(self):
        t, sock = self._wired()
        sock.fail = True
        t.send_payload(b"payload")
        assert 0 not in [x.path_id for x in t.scheduler.healthy_paths], "precondition: demoted"

        sock.fail = False
        sock.deliver(Frame(seq=1, path_id=0, payload=b"from the peer").pack())
        t.run_once()
        assert 0 in [x.path_id for x in t.scheduler.healthy_paths], (
            "a link that is demonstrably receiving is still marked unusable - "
            "home can answer keepalives forever and never send a byte of data"
        )

    def test_a_recovered_link_can_carry_data_again(self):
        """The symptom that mattered: not the flag, the traffic."""
        t, sock = self._wired()
        sock.fail = True
        t.send_payload(b"first")
        sock.fail = False
        sock.sent.clear()
        sock.deliver(Frame(seq=1, path_id=0, payload=b"inbound").pack())
        t.run_once()
        t.send_payload(b"second")
        assert any(b"second" in data for data, _addr in sock.sent), (
            "still cannot send data after receiving"
        )

    def test_a_keepalive_also_restores_health(self):
        """Keepalives were the one thing that always worked; they must not be
        the one thing that cannot heal the link."""
        t, sock = self._wired()
        sock.fail = True
        t.send_payload(b"payload")
        sock.fail = False
        sock.deliver(Frame(seq=0, path_id=0, payload=b"", flags=FLAG_KEEPALIVE).pack())
        t.run_once()
        assert 0 in [x.path_id for x in t.scheduler.healthy_paths]


def test_transport_samples_carrying_loss_for_adaptive_fanout(monkeypatch):
    from zippie.datapath import PathState, SendMode

    clock = _Clock()
    transport, _ = _transport(_clock=clock, adaptive_duplicate_loss_pct=20)
    for path_id in range(4):
        transport.scheduler.add_path(PathState(path_id, str(path_id)))
    losses = dict.fromkeys(range(4), 30.0)
    monkeypatch.setattr(transport, "_adaptive_loss_pct", lambda path_id, now: losses.get(path_id))
    monkeypatch.setattr(transport, "link_loss_resolution_pct", lambda _path_id: 5.0)
    monkeypatch.setattr(transport, "_heard_recently", lambda _path_id: True)
    for _ in range(3):
        clock.advance(2)
        transport.tick()
    assert transport.scheduler.select(SendMode.DUPLICATE) == [0, 1, 2, 3]
    losses[0] = None
    clock.advance(2)
    transport.tick()
    assert transport.scheduler.select(SendMode.DUPLICATE) == [0, 1]
    transport.close()


def test_adaptive_fanout_consumes_real_keepalive_loss():
    from zippie.datapath import SendMode

    clock = _Clock()
    transport, _ = _transport(_clock=clock, adaptive_duplicate_loss_pct=20)
    for path_id in range(4):
        transport.add_link(LinkEndpoint(path_id, str(path_id), None, ("127.0.0.1", 51900)))
    for cycle in range(20):
        transport.send_keepalives()
        for path_id in range(4):
            probe = max(transport._ka_sent[path_id])
            if cycle % 3:
                transport._note_keepalive_reply(probe, path_id)
                transport._link_rx[path_id] = clock()
        clock.advance(2)
        transport.tick()
    assert all(transport.link_loss_pct(path_id) > 20 for path_id in range(4))
    assert transport.scheduler.select(SendMode.DUPLICATE) == [0, 1, 2, 3]
    from zippie.transport import PEER_SILENT_S

    clock.advance(PEER_SILENT_S + 2)
    transport.tick()
    assert transport.scheduler.select(SendMode.DUPLICATE) == [0, 1]
    transport.close()


def test_adaptive_fanout_rejects_coarse_keepalive_loss_samples():
    from zippie.datapath import SendMode

    clock = _Clock()
    transport, _ = _transport(_clock=clock, adaptive_duplicate_loss_pct=20)
    for path_id in range(4):
        transport.add_link(LinkEndpoint(path_id, str(path_id), None, ("127.0.0.1", 51900)))
    transport.send_keepalives()
    transport.send_keepalives()
    for path_id in range(4):
        transport._note_keepalive_reply(max(transport._ka_sent[path_id]), path_id)
        transport._link_rx[path_id] = clock()
        assert transport.link_loss_pct(path_id) == 50
    for _ in range(5):
        clock.advance(2)
        transport.tick()
    assert transport.scheduler.select(SendMode.DUPLICATE) == [0, 1]
    transport.close()


def _adaptive_outcome(transport, path_id, *, lost):
    transport._ka_probe += 1
    probe = transport._ka_probe
    transport._adaptive_pending.setdefault(path_id, set()).add(probe)
    transport._note_ka_outcome(path_id, lost=lost, probe=probe)


def test_payload_only_traffic_cannot_refresh_old_probe_loss():
    from zippie.datapath import SendMode
    from zippie.transport import PEER_SILENT_S

    clock = _Clock()
    transport, _ = _transport(_clock=clock, adaptive_duplicate_loss_pct=20)
    for path_id in range(4):
        transport.add_link(LinkEndpoint(path_id, str(path_id), None, ("127.0.0.1", 51900)))
        for cycle in range(10):
            _adaptive_outcome(transport, path_id, lost=cycle < 3)
    for _ in range(3):
        clock.advance(2)
        transport.tick()
    assert transport.scheduler.select(SendMode.DUPLICATE) == [0, 1, 2, 3]
    clock.advance(PEER_SILENT_S)
    for path_id in range(4):
        transport._link_rx[path_id] = clock()
    transport.tick()
    assert transport.scheduler.select(SendMode.DUPLICATE) == [0, 1]
    assert transport.link_loss_pct(0) == 30
    for path_id in range(4):
        _adaptive_outcome(transport, path_id, lost=True)
    for _ in range(3):
        clock.advance(2)
        transport.tick()
    assert transport.scheduler.select(SendMode.DUPLICATE) == [0, 1]
    transport.close()


def test_readopted_same_id_requires_fresh_adaptive_probe_window():
    from zippie.datapath import SendMode

    clock = _Clock()
    transport, _ = _transport(_clock=clock, adaptive_duplicate_loss_pct=20)
    for path_id in range(4):
        transport.add_link(LinkEndpoint(path_id, str(path_id), None, ("127.0.0.1", 51900)))
        for cycle in range(10):
            _adaptive_outcome(transport, path_id, lost=cycle < 3)
    for _ in range(3):
        clock.advance(2)
        transport.tick()
    assert transport.scheduler.select(SendMode.DUPLICATE) == [0, 1, 2, 3]
    transport.remove_link(0)
    transport.add_link(LinkEndpoint(0, "0", None, ("127.0.0.1", 51900)))
    assert len(transport.scheduler.select(SendMode.DUPLICATE)) == 2
    clock.advance(2)
    transport.tick()
    assert len(transport.scheduler.select(SendMode.DUPLICATE)) == 2
    assert transport.link_loss_pct(0) == 30
    transport.close()


def test_low_threshold_below_resolution_is_disabled():
    clock = _Clock()
    transport, _ = _transport(_clock=clock, adaptive_duplicate_loss_pct=4.9)
    for _ in range(40):
        _adaptive_outcome(transport, 0, lost=True)
    assert transport._adaptive_loss_pct(0, clock()) is None
    transport.close()


@pytest.mark.parametrize("toggle", ["weight", "health"])
def test_returning_eligible_leg_needs_fresh_probe_outcomes(toggle):
    from zippie.datapath import SendMode

    clock = _Clock()
    transport, _ = _transport(_clock=clock, adaptive_duplicate_loss_pct=20)
    for path_id in range(4):
        transport.add_link(LinkEndpoint(path_id, str(path_id), None, ("127.0.0.1", 51900)))
        for cycle in range(10):
            _adaptive_outcome(transport, path_id, lost=cycle < 3)
    for _ in range(3):
        clock.advance(2)
        transport.tick()
    assert len(transport.scheduler.select(SendMode.DUPLICATE)) == 4
    if toggle == "weight":
        transport.set_link_weight(0, 0)
        transport.set_link_weight(0, 100)
    else:
        transport.set_link_health(0, False)
        transport.set_link_health(0, True)
    for _ in range(3):
        clock.advance(2)
        transport.tick()
    assert len(transport.scheduler.select(SendMode.DUPLICATE)) == 2
    assert transport.link_loss_pct(0) == 30
    transport.close()


@pytest.mark.parametrize("toggle", ["weight", "health"])
def test_late_old_probes_do_not_seed_new_eligibility_episode(toggle):
    clock = _Clock()
    transport, _ = _transport(_clock=clock, adaptive_duplicate_loss_pct=20)
    transport.add_link(LinkEndpoint(0, "0", None, ("127.0.0.1", 51900)))
    transport.send_keepalives()
    transport.send_keepalives()
    old_probe = max(transport._ka_sent[0])
    if toggle == "weight":
        transport.set_link_weight(0, 0)
        transport.set_link_weight(0, 100)
    else:
        transport.set_link_health(0, False)
        transport.set_link_health(0, True)
    transport._note_keepalive_reply(old_probe, 0)
    assert transport.link_loss_pct(0) == 50
    assert transport._adaptive_loss_pct(0, clock()) is None
    assert len(transport._adaptive_ka.get(0, [])) == 0
    transport.close()


def test_probe_sent_during_eligibility_change_is_not_adaptive_evidence(monkeypatch):
    clock = _Clock()
    transport, _ = _transport(_clock=clock, adaptive_duplicate_loss_pct=20)
    transport.add_link(LinkEndpoint(0, "0", None, ("127.0.0.1", 51900)))

    def send_with_transition(path_id, _wire):
        transport.set_link_weight(path_id, 0)
        transport.set_link_weight(path_id, 100)
        return True

    monkeypatch.setattr(transport, "_send_on", send_with_transition)
    transport.send_keepalives()
    probe = max(transport._ka_sent[0])
    transport._note_keepalive_reply(probe, 0)
    assert transport.link_loss_pct(0) == 0
    assert not transport._adaptive_ka.get(0)
    transport.close()


def test_concurrent_eligibility_change_during_probe_send(monkeypatch):
    import threading

    clock = _Clock()
    transport, _ = _transport(_clock=clock, adaptive_duplicate_loss_pct=20)
    transport.add_link(LinkEndpoint(0, "0", None, ("127.0.0.1", 51900)))
    sending = threading.Event()
    resume = threading.Event()

    def blocked_send(_path_id, _wire):
        sending.set()
        assert resume.wait(3)
        return True

    monkeypatch.setattr(transport, "_send_on", blocked_send)
    worker = threading.Thread(target=transport.send_keepalives)
    worker.start()
    try:
        assert sending.wait(3)
        transport.set_link_weight(0, 0)
        transport.set_link_weight(0, 100)
    finally:
        resume.set()
        worker.join(3)
    assert not worker.is_alive()
    probe = max(transport._ka_sent[0])
    transport._note_keepalive_reply(probe, 0)
    assert transport.link_loss_pct(0) == 0
    assert not transport._adaptive_ka.get(0)
    transport.close()


def test_immediate_keepalive_replies_do_not_leave_orphaned_probe_ids(monkeypatch):
    clock = _Clock()
    transport, _ = _transport(_clock=clock, adaptive_duplicate_loss_pct=20)
    transport.add_link(LinkEndpoint(0, "0", None, ("127.0.0.1", 51900)))

    def reply_during_send(path_id, wire):
        frame = Frame.unpack(wire)
        transport._note_keepalive_reply(frame.seq, path_id)
        return True

    monkeypatch.setattr(transport, "_send_on", reply_during_send)
    for _ in range(50):
        transport.send_keepalives()
    assert transport.link_loss_pct(0) == 0
    assert not transport._ka_sent.get(0)
    assert not transport._adaptive_pending.get(0)
    assert len(transport._adaptive_ka[0]) == 40
    transport.close()


def test_failed_probe_send_clears_its_reserved_probe(monkeypatch):
    clock = _Clock()
    transport, _ = _transport(_clock=clock, adaptive_duplicate_loss_pct=20)
    transport.add_link(LinkEndpoint(0, "0", None, ("127.0.0.1", 51900)))
    monkeypatch.setattr(transport, "_send_on", lambda *_args: False)
    transport.send_keepalives()
    assert not transport._ka_sent.get(0)
    assert not transport._adaptive_pending.get(0)
    assert transport.link_loss_pct(0) is None
    transport.close()


def test_nack_send_uses_snapshot_without_locking_socket_io(monkeypatch):
    import threading

    transport, _ = _transport()
    transport.add_link(LinkEndpoint(0, "0", None, ("127.0.0.1", 51900)))
    sending = threading.Event()
    resume = threading.Event()
    sent = []

    def blocked_send(path_id, _wire):
        sent.append(path_id)
        sending.set()
        assert resume.wait(3)
        return True

    monkeypatch.setattr(transport, "_send_on", blocked_send)
    worker = threading.Thread(target=transport._send_nack, args=(1,))
    worker.start()
    try:
        assert sending.wait(3)
        transport.remove_link(0)
    finally:
        resume.set()
        worker.join(3)
    assert not worker.is_alive()
    assert sent == [0]
    assert transport._healthy_path_ids() == []
    transport.close()


def test_send_payload_packs_without_holding_adaptive_lock(monkeypatch):
    import threading

    transport, _ = _transport()
    transport.add_link(LinkEndpoint(0, "0", None, ("127.0.0.1", 51900)))
    packing = threading.Event()
    resume = threading.Event()
    real_pack = transport._pack

    def paused_pack(frame):
        packing.set()
        assert resume.wait(3)
        return real_pack(frame)

    monkeypatch.setattr(transport, "_pack", paused_pack)
    worker = threading.Thread(target=transport.send_payload, args=(b"hello-world",))
    worker.start()
    try:
        assert packing.wait(3)
        acquired = transport._adaptive_lock.acquire(blocking=False)
        if acquired:
            transport._adaptive_lock.release()
        assert acquired, "_adaptive_lock was still held while _pack ran"
    finally:
        resume.set()
        worker.join(3)
    assert not worker.is_alive()
    transport.close()


def test_credit_leg_skips_health_update_when_already_healthy(monkeypatch):
    transport, _ = _transport()
    transport.add_link(LinkEndpoint(0, "0", None, ("127.0.0.1", 51900)))
    health_calls = []
    probe_calls = []
    monkeypatch.setattr(transport, "set_link_health", lambda pid, h: health_calls.append((pid, h)))
    monkeypatch.setattr(
        transport, "_home_probe_overdue", lambda pid: probe_calls.append(pid) or False
    )

    transport._credit_leg(0, 100)

    assert health_calls == []
    assert probe_calls == []
    assert transport._link_rx_bytes[0] == 128
    transport.close()


def test_credit_leg_restores_unhealthy_leg_and_respects_home_probe_overdue(monkeypatch):
    transport, _ = _transport(home_downstream=True)
    transport.add_link(LinkEndpoint(0, "0", None, ("127.0.0.1", 51900)))
    transport.set_link_health(0, False)

    overdue = [True]
    monkeypatch.setattr(transport, "_home_probe_overdue", lambda _pid: overdue[0])

    transport._credit_leg(0, 100)
    assert not transport.scheduler._paths[0].healthy

    overdue[0] = False
    transport._credit_leg(0, 100)
    assert transport.scheduler._paths[0].healthy
    transport.close()


def test_tick_hoists_healthy_path_lookup_across_due_nacks(monkeypatch):
    clock = _Clock()
    transport, created = _transport(_clock=clock)
    transport.add_link(LinkEndpoint(0, "0", None, ("127.0.0.1", 51900)))
    transport.nacks.note_gap([1, 2, 3])
    clock.advance(1.0)

    lookups = []
    real_healthy = transport._healthy_path_ids

    def counting_healthy():
        lookups.append(1)
        return real_healthy()

    monkeypatch.setattr(transport, "_healthy_path_ids", counting_healthy)
    transport.tick()

    assert len(lookups) == 1
    sent_seqs = [Frame.unpack(wire).seq for wire, _addr in created[1].sent]
    assert sent_seqs == [1, 2, 3]
    transport.close()


def _deliver_keepalive_reply(transport, path_id):
    sock = transport._socks[path_id]
    probe = Frame.unpack(sock.sent[-1][0]).seq
    sock.deliver(
        Frame(
            seq=probe,
            path_id=path_id,
            payload=b"",
            flags=FLAG_KEEPALIVE | FLAG_KEEPALIVE_REPLY,
        ).pack()
    )
    transport.run_once()


@pytest.mark.parametrize("home", [False, True])
def test_recovery_ignores_fresh_rtt_on_noncarrying_legs(home):
    clock = _Clock()
    t, _ = _transport(_clock=clock, home_downstream=home, reorder_deadline_ms=250)
    for pid, rtt in enumerate((30, 410, 500)):
        t.add_link(LinkEndpoint(pid, str(pid), None, ("192.0.2.1", 40000 + pid)))
        t._link_rtt[pid] = rtt
        t._peer_rtt[pid] = (rtt, clock())
    t.set_link_weight(1, 0)
    t.set_link_health(2, False)
    assert t._worst_known_rtt_ms() == 30
    t._maybe_adapt_recovery()
    clock.advance(1.1)
    t._maybe_adapt_recovery()
    assert t._adaptive.deadline_ms == 250
    t.set_link_weight(1, 20)
    clock.advance(1.1)
    t._maybe_adapt_recovery()
    assert t._adaptive.deadline_ms == 667
    t.close()


def test_keepalive_reply_does_not_reenable_shed_leg_for_nack_traffic():
    clock = _Clock()
    transport, _ = _transport(_clock=clock)
    transport.add_link(LinkEndpoint(0, "shed", "eth0", ("127.0.0.1", 51900), weight=0))
    transport.add_link(LinkEndpoint(1, "good", "eth1", ("127.0.0.1", 51901), weight=100))
    transport.set_link_health(0, False)

    transport.send_keepalives()
    assert Frame.unpack(transport._socks[0].sent[-1][0]).payload == b"\x00"
    assert Frame.unpack(transport._socks[1].sent[-1][0]).payload == b""
    clock.advance(0.02)
    _deliver_keepalive_reply(transport, 0)

    assert not transport.scheduler._paths[0].healthy
    assert transport.link_rtt_ms(0) == pytest.approx(20.0, abs=0.5)
    assert transport._healthy_path_ids() == [1]
    transport.send_keepalives()
    assert Frame.unpack(transport._socks[0].sent[-1][0]).payload == b"\x00"

    transport._socks[0].sent.clear()
    transport._socks[1].sent.clear()
    transport._send_nack(42)
    assert transport._socks[0].sent == []
    assert [Frame.unpack(wire).seq for wire, _addr in transport._socks[1].sent] == [42]

    transport._socks[0].sent.clear()
    transport._socks[1].sent.clear()
    transport.retransmit.record(7, b"lost-packet", 1)
    transport._answer_nack(7)
    assert transport._socks[0].sent == []
    retransmits = [Frame.unpack(wire) for wire, _addr in transport._socks[1].sent]
    assert [(f.seq, f.flags, f.payload) for f in retransmits] == [(7, 0x40, b"lost-packet")]
    transport.close()


def test_keepalive_reply_on_shed_leg_preserves_widened_duplicate_fanout(monkeypatch):
    from zippie.datapath import SendMode

    clock = _Clock()
    transport, _ = _transport(_clock=clock, adaptive_duplicate_loss_pct=20)
    transport.add_link(LinkEndpoint(0, "shed", "eth0", ("127.0.0.1", 51900), weight=0))
    for path_id in (1, 2, 3):
        transport.add_link(
            LinkEndpoint(
                path_id,
                f"good{path_id}",
                f"eth{path_id}",
                ("127.0.0.1", 51900 + path_id),
                weight=100,
            )
        )
    transport.set_link_health(0, False)

    losses = {1: 30.0, 2: 30.0, 3: 30.0}
    for _ in range(3):
        transport.scheduler.update_duplicate_loss(losses, 20.0)
    assert transport.scheduler.select(SendMode.DUPLICATE) == [1, 2, 3]

    resets = []
    real_reset = transport.scheduler._reset_duplicate_loss
    monkeypatch.setattr(
        transport.scheduler,
        "_reset_duplicate_loss",
        lambda: (resets.append(1), real_reset()),
    )

    for _ in range(3):
        transport.send_keepalives()
        clock.advance(0.02)
        _deliver_keepalive_reply(transport, 0)

    assert not transport.scheduler._paths[0].healthy
    assert resets == []
    assert transport.scheduler.select(SendMode.DUPLICATE) == [1, 2, 3]
    transport.close()


class TestDeliverAtOnceOnOneLeg:
    """#648. With one leg carrying, a gap is a loss rather than a slow leg, so
    a router that was given the setting hands every packet up as it arrives. Two
    legs carrying again put the order back.

    The router dials its legs and can count them. Home learns a leg only when it
    speaks, so it refuses the setting, as the Go home role does.
    """

    PEER = ("192.0.2.9", 51900)
    WG = ("127.0.0.1", 51821)

    def _end(self, home, clock, created, **kw):
        t = Transport(
            ("127.0.0.1", 51820),
            socket_factory=_factory(created),
            selector_factory=_FakeSelector,
            roam=home,
            home_downstream=home,
            reorder_deadline_ms=150,
            wg_peer=self.WG,
            _clock=clock,
            epoch=1,
            **kw,
        )
        t.add_link(LinkEndpoint(0, "wan" if home else "a", None, self.PEER))
        if home:
            # What build_home_transport does: the one listener is held out of
            # scheduling until a frame proves where the path is.
            t.set_link_health(0, False)
        return t

    def _second_leg(self, t):
        t.add_link(LinkEndpoint(1, "b", None, self.PEER))

    def _arrive(self, t, seq, payload, path_id=0, flags=0):
        wire = Frame(seq=seq, path_id=path_id, payload=payload, flags=flags, epoch=1).pack()
        return t._on_link_data(wire, path_id, self.PEER)

    @staticmethod
    def _tick(t, created, out):
        """One pass of the loop. What a tick hands to WireGuard goes out on
        the local socket, which is the first one the transport opened."""
        t.tick()
        out.extend(data for data, _addr in created[0].sent)
        created[0].sent.clear()

    @pytest.mark.parametrize("home", [False, True])
    def test_with_it_off_one_leg_still_delivers_in_order(self, home):
        clock = _Clock()
        created = []
        t = self._end(home, clock, created, deliver_at_once_on_one_leg=False)
        try:
            out = []
            assert self._arrive(t, 0, b"a") == [b"a"]
            assert self._arrive(t, 1, b"b") == [b"b"]
            out += [b"a", b"b"]
            assert self._arrive(t, 3, b"d") == [], "a packet behind a gap waits"
            self._tick(t, created, out)
            assert out == [b"a", b"b"], "not before the deadline"
            clock.advance(0.2)
            self._tick(t, created, out)
            assert out == [b"a", b"b", b"d"]
            assert t.reassembler.stats.gaps_abandoned == 1
        finally:
            t.close()

    def test_with_it_on_one_leg_delivers_across_a_loss(self):
        clock = _Clock()
        created = []
        t = self._end(False, clock, created, deliver_at_once_on_one_leg=True)
        try:
            assert self._arrive(t, 0, b"a") == [b"a"]
            assert self._arrive(t, 1, b"b") == [b"b"]
            assert self._arrive(t, 3, b"d") == [b"d"], "seq 2 is lost; 3 must not wait for it"
            assert self._arrive(t, 4, b"e") == [b"e"]
            assert 2 in t.nacks._pending, "the gap is still asked for"
        finally:
            t.close()

    def test_a_late_repair_is_not_delivered_twice(self):
        clock = _Clock()
        created = []
        t = self._end(False, clock, created, deliver_at_once_on_one_leg=True)
        try:
            out = []
            for seq, payload in ((0, b"a"), (1, b"b"), (3, b"d"), (4, b"e")):
                out += self._arrive(t, seq, payload)
            assert out == [b"a", b"b", b"d", b"e"]
            out += self._arrive(t, 2, b"c", flags=FLAG_RETRANSMIT)
            assert self._arrive(t, 2, b"c", flags=FLAG_RETRANSMIT) == [], "a second copy"
            clock.advance(0.2)
            self._tick(t, created, out)
            assert out == [b"a", b"b", b"d", b"e", b"c"]
            assert t.reassembler.stats.duplicates_dropped == 1
            assert t.reassembler.stats.gaps_abandoned == 0
        finally:
            t.close()

    def test_a_second_carrying_leg_restores_ordered_delivery(self):
        clock = _Clock()
        created = []
        t = self._end(False, clock, created, deliver_at_once_on_one_leg=True)
        try:
            out = []
            for seq, payload in ((0, b"a"), (1, b"b"), (3, b"d")):
                out += self._arrive(t, seq, payload)
            self._second_leg(t)
            assert self._arrive(t, 5, b"f", path_id=1) == [], "two legs carry: 5 waits for 4"
            out += self._arrive(t, 4, b"e")
            clock.advance(0.2)
            self._tick(t, created, out)
            assert out == [b"a", b"b", b"d", b"e", b"f"]
        finally:
            t.close()

    def test_losing_a_leg_down_to_one_releases_held_packets_once(self):
        clock = _Clock()
        created = []
        t = self._end(False, clock, created, deliver_at_once_on_one_leg=True)
        try:
            out = [b"a", b"b"]
            self._second_leg(t)
            assert self._arrive(t, 0, b"a") == [b"a"]
            assert self._arrive(t, 1, b"b") == [b"b"]
            assert self._arrive(t, 3, b"d", path_id=1) == []
            assert self._arrive(t, 4, b"e", path_id=1) == []
            self._tick(t, created, out)
            assert out == [b"a", b"b"], "two legs carry: nothing is released"

            t.remove_link(1)
            self._tick(t, created, out)
            assert out == [b"a", b"b", b"d", b"e"]
            self._tick(t, created, out)
            assert out == [b"a", b"b", b"d", b"e"], "released once"
            assert 2 in t.nacks._pending, "the gap in front is still asked for"

            clock.advance(0.2)
            self._tick(t, created, out)
            assert out == [b"a", b"b", b"d", b"e"]
            assert (t.reassembler.stats.gaps_abandoned, t.reassembler.stats.lost_estimate) == (1, 1)
        finally:
            t.close()

    def test_the_home_end_refuses_it(self):
        """Home would count one leg while the first packet of a second one is still
        on its way, and hand up out of order what that packet belongs before."""
        with pytest.raises(ValueError, match="home end cannot tell how many legs"):
            self._end(True, _Clock(), [], deliver_at_once_on_one_leg=True)
