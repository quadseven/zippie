"""Send failover, retransmit fallback, and multi-candidate NACK delivery."""

from __future__ import annotations

import errno

from zippie.classify import ClassifierConfig
from zippie.datapath import Frame, Reassembler
from zippie.transport import FLAG_RETRANSMIT, LinkEndpoint, Transport


class _FakeSocket:
    def __init__(self, device=None, bind=None):
        self.device = device
        self.bind = bind
        self.sent: list[tuple[bytes, tuple[str, int]]] = []
        self.fail = False
        self.closed = False

    def sendto(self, data: bytes, addr: tuple[str, int]) -> int:
        if self.fail:
            raise OSError(errno.ENETUNREACH, "Network is unreachable")
        self.sent.append((data, addr))
        return len(data)

    def setblocking(self, _flag: bool) -> None:
        pass

    def setsockopt(self, _level: int, _option: int, _value: bytes) -> None:
        pass

    def close(self) -> None:
        self.closed = True

    def fileno(self) -> int:
        return -1

    def getsockname(self) -> tuple[str, int]:
        return self.bind or ("127.0.0.1", 0)


class _FakeSelector:
    def register(self, _fileobj, _events, _data) -> None:
        pass

    def unregister(self, _fileobj) -> None:
        pass

    def select(self, _timeout=0):
        return []

    def close(self) -> None:
        pass


class _Clock:
    def __init__(self, start: float = 1000.0) -> None:
        self.t = start

    def __call__(self) -> float:
        return self.t

    def advance(self, seconds: float) -> None:
        self.t += seconds


def _make_transport(clock: _Clock | None = None) -> tuple[Transport, list[_FakeSocket]]:
    created: list[_FakeSocket] = []

    def factory(device=None, bind=None):
        sock = _FakeSocket(device, bind)
        created.append(sock)
        return sock

    t = Transport(
        ("127.0.0.1", 51820),
        socket_factory=factory,
        selector_factory=_FakeSelector,
        _clock=clock or _Clock(),
        epoch=42,
    )
    t.classifier.config = ClassifierConfig(duplicate_enabled=False)
    return t, created


def test_single_link_oserror_fails_over_to_backup_link():
    t, created = _make_transport()
    t.add_link(LinkEndpoint(0, "eth0", None, ("198.51.100.10", 51900), weight=10))
    t.add_link(LinkEndpoint(1, "lte", None, ("198.51.100.11", 51901), weight=10))
    eth0_sock, lte_sock = created[1], created[2]
    eth0_sock.fail = True

    p0 = b"A" * 500
    p1 = b"B" * 500
    send0 = t.send_payload(p0)
    send1 = t.send_payload(p1)

    assert send0 == 1
    assert send1 == 1
    assert t.stats.send_errors == 1
    assert len(eth0_sock.sent) == 0
    assert len(lte_sock.sent) == 2

    f0 = Frame.unpack(lte_sock.sent[0][0])
    f1 = Frame.unpack(lte_sock.sent[1][0])
    assert f0.seq == 0
    assert f0.path_id == 1
    assert f0.flags == 0
    assert f0.epoch == 42
    assert f0.payload == p0
    assert f1.seq == 1
    assert f1.path_id == 1

    answer = t.retransmit.on_nack(0)
    assert answer == (p0, 1)
    assert t.retransmit.stats.unanswerable == 0


def test_rate_limited_link_fails_over_without_gaps():
    clock = _Clock()
    t, created = _make_transport(clock=clock)
    t.add_link(LinkEndpoint(0, "eth0", None, ("198.51.100.10", 51900), weight=10, max_kbps=8))
    t.add_link(LinkEndpoint(1, "lte", None, ("198.51.100.11", 51901), weight=10, max_kbps=0))
    eth0_sock, lte_sock = created[1], created[2]

    reassembler = Reassembler(reorder_deadline_ms=250)
    sent_payloads = [bytes([i % 256]) * 500 for i in range(10)]
    delivered: list[bytes] = []

    for payload in sent_payloads:
        before_eth0 = len(eth0_sock.sent)
        before_lte = len(lte_sock.sent)
        assert t.send_payload(payload) == 1
        new_frames = eth0_sock.sent[before_eth0:] + lte_sock.sent[before_lte:]
        assert len(new_frames) == 1
        frame = Frame.unpack(new_frames[0][0])
        delivered.extend(reassembler.push(frame))

    # Equal weights (10/10) schedule 5 of 10 frames onto eth0 and 5 onto lte.
    # On a frozen clock, eth0's 8 kbps bucket (1000-byte capacity) admits 1
    # 517-byte frame (17-byte header + 500-byte payload, leaving 483 bytes)
    # and refuses the remaining 4, which all fail over to lte (5 + 4 = 9).
    assert t.stats.rate_limited == 4
    assert len(eth0_sock.sent) == 1
    assert len(lte_sock.sent) == 9
    assert all(Frame.unpack(wire).path_id == 1 for wire, _ in lte_sock.sent)
    assert delivered == sent_payloads
    assert reassembler.stats.delivered == len(sent_payloads)
    assert reassembler.stats.gaps_abandoned == 0
    assert reassembler.stats.lost_estimate == 0


def test_all_links_failed_still_records_for_nack_recovery():
    clock = _Clock()
    t, created = _make_transport(clock=clock)
    t.add_link(LinkEndpoint(0, "eth0", None, ("198.51.100.10", 51900), weight=10))
    t.add_link(LinkEndpoint(1, "lte", None, ("198.51.100.11", 51901), weight=10))
    eth0_sock, lte_sock = created[1], created[2]
    eth0_sock.fail = True
    lte_sock.fail = True

    # WireGuard type-4 data packet so client_payload_tx_bytes accounting is checked.
    p0 = b"\x04\x00\x00\x00" + bytes(28) + b"payload-zero"
    assert t.send_payload(p0) == 0
    assert t.stats.client_payload_tx_bytes == 0
    assert t.stats.send_errors == 2

    # Recover lte before answering NACK for seq 0.
    lte_sock.fail = False
    t.set_link_health(1, True)

    t._answer_nack(0)
    assert t.retransmit.stats.unanswerable == 0
    assert len(lte_sock.sent) == 1
    resent = Frame.unpack(lte_sock.sent[0][0])
    assert resent.seq == 0
    assert resent.path_id == 1
    assert resent.flags == FLAG_RETRANSMIT
    assert resent.payload == p0


def test_answer_nack_fails_over_on_oserror():
    t, created = _make_transport()
    t.add_link(LinkEndpoint(0, "eth0", None, ("198.51.100.10", 51900), weight=10))
    t.add_link(LinkEndpoint(1, "lte1", None, ("198.51.100.11", 51901), weight=10))
    t.add_link(LinkEndpoint(2, "lte2", None, ("198.51.100.12", 51902), weight=10))
    lte1_sock, lte2_sock = created[2], created[3]
    lte1_sock.fail = True

    t.retransmit.record(7, b"lost-packet", path_id=0)
    t._answer_nack(7)

    assert t.stats.send_errors == 1
    assert len(lte1_sock.sent) == 0
    assert len(lte2_sock.sent) == 1
    resent = Frame.unpack(lte2_sock.sent[0][0])
    assert resent.seq == 7
    assert resent.path_id == 2
    assert resent.flags == FLAG_RETRANSMIT
    assert resent.payload == b"lost-packet"


def test_answer_nack_fails_over_on_rate_limit():
    clock = _Clock()
    t, created = _make_transport(clock=clock)
    t.add_link(LinkEndpoint(0, "eth0", None, ("198.51.100.10", 51900), weight=10))
    t.add_link(LinkEndpoint(1, "lte1", None, ("198.51.100.11", 51901), weight=10, max_kbps=8))
    t.add_link(LinkEndpoint(2, "lte2", None, ("198.51.100.12", 51902), weight=10))
    lte1_sock, lte2_sock = created[2], created[3]

    # Exhaust lte1's token bucket (1000 bytes capacity at 8 kbps).
    assert t._buckets[1].allow(1000)
    t.retransmit.record(9, b"R" * 500, path_id=0)
    t._answer_nack(9)

    assert t.stats.rate_limited == 1
    assert len(lte1_sock.sent) == 0
    assert len(lte2_sock.sent) == 1
    resent = Frame.unpack(lte2_sock.sent[0][0])
    assert resent.seq == 9
    assert resent.path_id == 2
    assert resent.flags == FLAG_RETRANSMIT
    assert resent.payload == b"R" * 500


def test_failover_skips_weight_zero_leg_when_carrying_backup_exists():
    t, created = _make_transport()
    t.add_link(LinkEndpoint(0, "eth0", None, ("198.51.100.10", 51900), weight=10))
    t.add_link(LinkEndpoint(1, "probation", None, ("198.51.100.11", 51901), weight=0))
    t.add_link(LinkEndpoint(2, "lte", None, ("198.51.100.12", 51902), weight=10))
    eth0_sock, probation_sock, lte_sock = created[1], created[2], created[3]
    eth0_sock.fail = True

    assert t.send_payload(b"X" * 500) == 1
    assert len(probation_sock.sent) == 0
    assert len(lte_sock.sent) == 1
    assert Frame.unpack(lte_sock.sent[0][0]).path_id == 2
