"""A reserve leg steps in within a second, and costs nothing before and after."""

from __future__ import annotations

import pytest

from tests.test_home_transport import _assert_downstream_targets, _fake_home
from tests.test_packet_mode_datapath import _agent
from zippie.datapath import FLAG_FIRST, FLAG_KEEPALIVE, FLAG_KEEPALIVE_REPLY, Frame
from zippie.go_datapath import GoDatapath, GoEngine
from zippie.models import PathState
from zippie.transport import FLAG_NACK
from zippie.transport import LinkEndpoint

FIRST, RESERVE = ("192.0.2.1", 40003), ("192.0.2.1", 40007)
SOURCES = {3: FIRST, 7: RESERVE}


def rest(next_seq: int) -> bytes:
    """What the router's probe says on a leg it does not use: zero, then the number
    of its next packet. TestARestNoticeNamesTheNextPacket holds the other side."""
    return b"\0" + next_seq.to_bytes(8, "big")


@pytest.fixture
def home():
    transport, sockets = _fake_home()
    now = [transport._clock()]
    transport._clock = lambda: now[0]

    def arrive(path_id, *, seq=0, payload=b"", flags=FLAG_KEEPALIVE):
        frame = Frame(seq=seq, path_id=path_id, payload=payload, flags=flags, epoch=10)
        transport._on_link_data(frame.pack(), path_id=0, addr=SOURCES[path_id])

    def wait(seconds):
        now[0] += seconds

    yield transport, sockets[1].sent, arrive, wait
    transport.close()


def test_home_follows_a_takeover_at_once_and_goes_back(home):
    transport, sent, arrive, wait = home
    arrive(3)
    _assert_downstream_targets(transport, sent, {FIRST})

    wait(0.6)  # the router's silence, before the reserve sends its first packet
    arrive(7, seq=1, payload=b"data", flags=0)
    _assert_downstream_targets(transport, sent, {RESERVE})

    arrive(3)
    _assert_downstream_targets(transport, sent, {FIRST, RESERVE})
    arrive(7, seq=1, payload=rest(2))
    _assert_downstream_targets(transport, sent, {FIRST})


def test_home_drops_a_leg_that_falls_silent_just_after_the_reserve_came_in(home):
    """The way down can die before the way up does. The router then takes over while
    home has still heard the old leg a moment ago."""
    transport, sent, arrive, wait = home
    arrive(3)
    wait(0.05)
    arrive(7, seq=1, payload=b"data", flags=0)
    _assert_downstream_targets(transport, sent, {FIRST, RESERVE})

    wait(0.4)
    arrive(7, seq=2, payload=b"data", flags=0)
    _assert_downstream_targets(transport, sent, {RESERVE})
    arrive(3)
    _assert_downstream_targets(transport, sent, {FIRST, RESERVE})


def test_a_leg_heard_after_the_reserve_came_in_is_kept(home):
    """An idle leg is heard only twice a second, so silence alone says too little."""
    transport, sent, arrive, wait = home
    arrive(3)
    wait(0.05)
    arrive(7, seq=1, payload=b"data", flags=0)
    wait(0.1)
    arrive(3)
    wait(0.45)
    arrive(7, seq=2, payload=b"data", flags=0)
    _assert_downstream_targets(transport, sent, {FIRST, RESERVE})


def test_a_leg_that_is_put_back_replaces_nobody(home):
    """Two quiet legs would otherwise drop each other in turn."""
    transport, sent, arrive, wait = home
    arrive(3)
    wait(0.6)
    arrive(7, seq=1, payload=b"data", flags=0)
    _assert_downstream_targets(transport, sent, {RESERVE})
    for path_id in (3, 7, 3, 7, 3):
        wait(0.45)
        arrive(path_id)
        _assert_downstream_targets(transport, sent, {FIRST, RESERVE})


def test_home_leaves_a_resting_leg_alone_and_takes_it_again(home):
    transport, sent, arrive, wait = home
    arrive(3)
    arrive(7)
    for probe in range(3):
        arrive(7, seq=probe, payload=rest(1))
    for _ in range(10):
        wait(2)
        arrive(3)
        sent.clear()
        transport.tick()
        assert RESERVE not in {addr for _data, addr in sent}

    wait(0.6)
    arrive(7, seq=1, payload=b"data", flags=0)
    _assert_downstream_targets(transport, sent, {RESERVE})


def test_a_late_frame_does_not_bring_a_resting_leg_back(home):
    """The reserve may have a data limit, and the router has no notice left to send."""
    transport, sent, arrive, wait = home
    arrive(3)
    arrive(7, seq=40, payload=b"data", flags=0)
    for probe in (11, 12, 13):
        arrive(7, seq=probe, payload=rest(42))
    arrive(7, seq=41, payload=b"late", flags=0)
    arrive(7, seq=10)  # a late probe
    arrive(7, seq=5, flags=FLAG_KEEPALIVE | FLAG_KEEPALIVE_REPLY)  # a late answer
    arrive(7, seq=41, flags=FLAG_NACK)
    _assert_downstream_targets(transport, sent, {FIRST})
    arrive(7, seq=42, payload=b"new", flags=0)
    _assert_downstream_targets(transport, sent, {FIRST, RESERVE})


def test_a_data_frame_with_the_bit_of_an_answer_is_a_new_use(home):
    """The bit means an answer on a probe alone. On data it says that the packet goes first."""
    transport, sent, arrive, wait = home
    arrive(3)
    arrive(7, seq=11, payload=rest(42))
    arrive(7, seq=42, payload=b"new", flags=FLAG_FIRST)
    _assert_downstream_targets(transport, sent, {FIRST, RESERVE})


def test_home_leaves_a_silent_leg_alone_until_the_router_uses_it_again(home):
    """Its probes may arrive while its answers do not. The router says on them that it
    does not use the leg, and home still answers, which is how the leg gets back."""
    transport, sent, arrive, wait = home
    arrive(3)
    wait(0.6)
    arrive(7, seq=9, payload=b"data", flags=0)
    sent.clear()
    arrive(3, seq=20, payload=rest(10))
    assert [addr for _data, addr in sent] == [FIRST], "no answer to the router's question"
    _assert_downstream_targets(transport, sent, {RESERVE})
    arrive(3, seq=21)  # an ordinary probe, also without any packet to send
    _assert_downstream_targets(transport, sent, {FIRST, RESERVE})


def test_a_restarted_router_starts_its_numbers_over(home):
    transport, sent, arrive, wait = home
    arrive(3)
    arrive(7, seq=9000, payload=rest(9000))
    wait(30)
    for path_id in (3, 7):
        raw = Frame(seq=0, path_id=path_id, payload=b"data", flags=0, epoch=11).pack()
        transport._on_link_data(raw, path_id=0, addr=SOURCES[path_id])
    _assert_downstream_targets(transport, sent, {FIRST, RESERVE})


def test_a_leg_that_joins_replaces_nobody_who_is_heard(home):
    transport, sent, arrive, wait = home
    arrive(3)
    wait(0.3)
    arrive(7)
    _assert_downstream_targets(transport, sent, {FIRST, RESERVE})


class _Engine:
    def __init__(self):
        self.reserves = []

    def set_reserves(self, links):
        self.reserves.append({link.name: link for link in links})

    def add_link(self, link):
        return True

    def link_rx_age_s(self, path_id):
        return 0.0

    def link_rtt_ms(self, path_id):
        return 12.0

    def client_idle_for_s(self):
        return 0.0

    def stats_dict(self):
        return {"client_idle_s": 0.0, "client_payload_bytes": 0}

    def link_bytes(self):
        return {}

    def send_keepalives(self, *args):
        pass

    def set_link_health(self, *args):
        pass

    def set_link_weight(self, *args):
        pass


def _bond(tmp_path, *, tiers=(1, 2), **over):
    agent = _agent(tmp_path)
    agent.config.policy.datapath_impl = "go"
    agent.config.policy.home_port = 51902
    agent._home_ip = "203.0.113.9"
    for name, value in over.items():
        setattr(agent.config.policy, name, value)
    for number, path in enumerate(agent.paths):
        path.config.tier = tiers[number]
        path.state = PathState.UP
        path.effective_weight = 100
    agent._transport = _Engine()
    agent.sync_transport()
    return agent


def test_the_engine_gets_the_next_tier_as_silent_reserves(tmp_path):
    agent = _bond(tmp_path)
    (given,) = agent._transport.reserves
    reserve = agent.paths[1]
    assert list(given) == [reserve.name]
    link = given[reserve.name]
    assert (link.weight, link.device, link.remote) == (0, reserve.interface, ("203.0.113.9", 51902))
    assert agent._transport_ids[reserve.name] not in agent._transport_links


@pytest.mark.parametrize("change", ["same tier", "down", "disabled", "evicted"])
def test_a_leg_that_carries_or_cannot_is_no_reserve(tmp_path, change):
    agent = _bond(tmp_path)
    reserve = agent.paths[1]
    if change == "same tier":
        reserve.config.tier = 1
    elif change == "down":
        reserve.state = PathState.DOWN
    elif change == "disabled":
        reserve.config.enabled = False
    else:
        reserve.evicted = True
    agent.sync_transport()
    assert agent._transport.reserves[-1] == {}


@pytest.mark.parametrize("off", [{"takeover_after_ms": 0}, {"datapath_impl": "python"}])
def test_the_switch_and_the_python_datapath_hand_over_nothing(tmp_path, off):
    assert _bond(tmp_path, **off)._transport.reserves == []


def test_the_adapter_sends_reserves_beside_the_links_and_the_link_wins(tmp_path):
    engine = GoEngine(socket_path=tmp_path / "s", takeover_after_ms=500)
    port = GoDatapath(("127.0.0.1", 51830), engine, fallback=lambda: None)
    assert "-takeover-after=500ms" in port._argv
    calls = []
    port._up = True
    port._control.call = lambda cmd, **fields: calls.append((cmd, fields)) or {}
    link = LinkEndpoint(2, "b", None, ("192.0.2.9", 51902), weight=0)
    port.set_reserves([link])
    port.set_reserves([link])
    assert len(calls) == 1, "an unchanged set is not sent again"
    assert [(s["path_id"], s["reserve"]) for s in calls[0][1]["links"]] == [(2, True)]

    port._links[2] = port._spec(link)
    port._sync(refresh=False)
    assert [(s["path_id"], s["reserve"]) for s in calls[-1][1]["links"]] == [(2, False)]


def test_a_leg_that_stops_carrying_keeps_its_socket(tmp_path):
    """One request turns the link into a reserve. Gone from a request in between, the
    engine would close the socket."""
    port = GoDatapath(
        ("127.0.0.1", 51830), GoEngine(socket_path=tmp_path / "s"), fallback=lambda: None
    )
    sets = []
    port._up = True

    def call(cmd, **fields):
        if cmd == "sync_links":
            sets.append({s["path_id"]: s["reserve"] for s in fields["links"]})

    port._control.call = call
    agent = _bond(tmp_path, tiers=(1, 1))
    for path in agent.paths:
        pid = agent._transport_ids[path.name]
        port._links[pid] = port._spec(LinkEndpoint(pid, path.name, None, ("192.0.2.9", 51902)))
    agent._transport = port
    port.link_rx_age_s = lambda path_id: 0.0
    port.link_bytes = dict
    agent.paths[1].config.tier = 2
    agent.sync_transport()
    demoted = agent._transport_ids[agent.paths[1].name]
    assert sets and all(demoted in links for links in sets)
    assert sets[-1][demoted] is True
