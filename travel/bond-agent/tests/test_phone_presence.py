"""A known phone on the LAN whose relay is not running (#691).

The phone says nothing here. The router works it out from its own neighbour
table and a refused datagram, so an app build that never says why it stopped is
covered too.
"""

from __future__ import annotations

import errno
import socket
from dataclasses import replace

import pytest

from zippie.dynamic import DynamicLeg
from zippie.phone_presence import (
    CHECK_INTERVAL_S,
    FRESH_S,
    MAX_KNOWN_PHONES,
    PhonePresence,
    read_neighbours,
    relay_port_refused,
)
from tests.test_console_seam import PHONE_HOST, _agent

HERE = "192.0.2.20"
MOVED = "192.0.2.21"
HARDWARE = "hw-of-phone"
OTHER = "hw-of-another"


def _leg(name="phone", host=HERE):
    return DynamicLeg(name=name, label=name, host=host, port=51999, expires_at=0.0)


class Lan:
    """The two facts the router reads, under the test's control."""

    def __init__(self):
        self.now = 1000.0
        self.table = {HERE: HARDWARE}
        self.closed: set[str] = set()
        self.asked: list[tuple[str, int]] = []
        self.presence = PhonePresence(
            neighbours=lambda: dict(self.table),
            refused=self._refused,
            clock=lambda: self.now,
        )

    def _refused(self, host, port):
        self.asked.append((host, port))
        return host in self.closed

    def was_a_leg(self, *legs):
        """The phone announced, was checked once, and its lease then ended."""
        self.presence.observe(legs or [_leg()])
        self.presence.check()
        self.presence.observe([])


@pytest.fixture
def lan():
    return Lan()


def test_a_phone_that_refuses_its_relay_port_is_here_with_no_relay(lan):
    lan.was_a_leg()
    lan.closed = {HERE}
    lan.presence.check()
    assert lan.presence.idle() == {"phone": 0.0}
    lan.now += CHECK_INTERVAL_S
    lan.presence.check()
    assert lan.presence.idle() == {"phone": CHECK_INTERVAL_S}


def test_a_phone_that_left_by_choice_is_not_probed(lan):
    """Off by choice is not a failed path, and nothing here wakes it (#522)."""
    lan.was_a_leg()
    lan.closed = {HERE}
    lan.presence.check()
    assert lan.presence.idle() == {"phone": 0.0}
    lan.asked.clear()
    lan.presence.observe([], by_choice={"phone"})
    lan.presence.check()
    assert lan.asked == []
    assert lan.presence.idle() == {}


def test_no_answer_proves_nothing(lan):
    """Gone, asleep, or running a relay that ignores strangers."""
    lan.was_a_leg()
    lan.presence.check()
    assert lan.asked == [(HERE, 51999)]
    assert lan.presence.idle() == {}


def test_a_phone_that_left_the_neighbour_table_is_not_asked_for(lan):
    lan.was_a_leg()
    lan.closed = {HERE}
    lan.table = {}
    lan.presence.check()
    assert lan.asked == [] and lan.presence.idle() == {}


def test_the_phone_is_followed_to_a_new_address(lan):
    lan.was_a_leg()
    lan.table = {MOVED: HARDWARE}
    lan.closed = {MOVED}
    lan.presence.check()
    assert lan.asked == [(MOVED, 51999)] and "phone" in lan.presence.idle()


def test_another_device_on_the_old_address_is_not_the_phone(lan):
    lan.was_a_leg()
    lan.table = {HERE: OTHER}
    lan.closed = {HERE}
    lan.presence.check()
    assert lan.asked == [] and lan.presence.idle() == {}


def test_a_phone_whose_hardware_address_was_never_seen_is_not_guessed_at(lan):
    lan.table = {}
    lan.was_a_leg()
    lan.table = {HERE: OTHER}
    lan.closed = {HERE}
    lan.presence.check()
    assert lan.asked == [] and lan.presence.idle() == {}


def test_a_live_leg_is_never_probed_and_clears_the_finding(lan):
    lan.was_a_leg()
    lan.closed = {HERE}
    lan.presence.check()
    lan.presence.observe([_leg()])
    assert lan.presence.idle() == {}
    lan.asked.clear()
    lan.presence.check()
    assert lan.asked == [] and lan.presence.idle() == {}


def test_an_answer_from_before_the_phone_moved_is_not_written_on_it(lan):
    """During the probe the phone comes back at another address and leaves again."""

    def moves_meanwhile(host, port):
        lan.presence.observe([_leg(host=MOVED)])
        lan.presence.observe([])
        return True

    lan.was_a_leg()
    lan.presence._refused = moves_meanwhile
    lan.presence.check()
    assert lan.presence.idle() == {}


def test_a_finding_lapses_when_nothing_repeats_it(lan):
    lan.was_a_leg()
    lan.closed = {HERE}
    lan.presence.check()
    lan.now += FRESH_S + 1
    assert lan.presence.idle() == {}


def test_the_number_of_known_phones_is_capped(lan):
    legs = [_leg(f"phone-{i}", f"192.0.2.{i + 1}") for i in range(MAX_KNOWN_PHONES + 1)]
    lan.table = {leg.host: f"hw-{i}" for i, leg in enumerate(legs)}
    for leg in legs:
        lan.was_a_leg(leg)
    lan.closed = set(lan.table)
    lan.presence.check()
    idle = lan.presence.idle()
    assert len(idle) == MAX_KNOWN_PHONES and "phone-0" not in idle


def test_checks_run_on_their_own_thread_and_not_more_often_than_the_interval(lan):
    lan.was_a_leg()
    lan.closed = {HERE}
    for _ in range(3):
        lan.presence.start_check_if_due()
        lan.presence._worker.join(5)
    assert len(lan.asked) == 1
    lan.now += CHECK_INTERVAL_S
    lan.presence.start_check_if_due()
    lan.presence._worker.join(5)
    assert len(lan.asked) == 2


def test_a_router_out_of_threads_keeps_its_control_loop(lan, monkeypatch, caplog):
    def no_threads(_self):
        raise RuntimeError("can't start new thread")

    lan.was_a_leg()
    monkeypatch.setattr("threading.Thread.start", no_threads)
    lan.presence.start_check_if_due()
    assert "phone check not started" in caplog.text
    monkeypatch.undo()
    lan.now += CHECK_INTERVAL_S
    lan.presence.start_check_if_due()
    lan.presence._worker.join(5)
    assert len(lan.asked) == 1


def test_the_neighbour_table_is_read_and_unresolved_entries_are_skipped(tmp_path):
    table = tmp_path / "arp"
    table.write_text(
        "IP address       HW type     Flags       HW address            Mask     Device\n"
        f"{HERE}       0x1         0x2         HW-ONE     *        br-lan\n"
        f"{MOVED}       0x1         0x0         HW-TWO     *        br-lan\n"
        "short line\n"
        "192.0.2.22       0x1         zz          HW-THREE     *        br-lan\n"
        "192.0.2.23       0x1         0x2         HW-FOUR     *        eth0\n"
        f"192.0.2.24       0x1         0x2         {':'.join(['00'] * 6)}     *        br-lan\n"
    )
    assert read_neighbours(table) == {HERE: "hw-one"}
    assert read_neighbours(tmp_path / "absent") == {}


def test_a_phone_that_joins_while_the_table_is_read_is_not_taken_for_another_device():
    lan = Lan()
    lan.presence.observe([_leg("seed", "192.0.2.30")])
    before = {HERE: OTHER}

    def read_and_join():
        lan.presence.observe([_leg("seed", "192.0.2.30"), _leg()])
        return before

    lan.presence._neighbours = read_and_join
    lan.presence.check()
    lan.presence.observe([])
    # The phone has left. The other device is there, on a new address.
    lan.presence._neighbours = lambda: {MOVED: OTHER}
    lan.closed = {MOVED}
    lan.presence.check()
    assert lan.presence.idle() == {}


def test_a_phone_that_leaves_while_the_table_is_read_does_not_get_the_next_device():
    lan = Lan()
    lan.presence.observe([_leg()])

    def read_and_leave():
        lan.presence.observe([])
        return {HERE: OTHER}

    lan.presence._neighbours = read_and_leave
    lan.presence.check()
    lan.presence._neighbours = lambda: {MOVED: OTHER}
    lan.closed = {MOVED}
    lan.presence.check()
    assert lan.presence.idle() == {}


def test_the_next_device_at_the_address_of_a_running_lease_is_not_the_phone():
    lan = Lan()
    lan.presence.observe([_leg()])
    lan.presence.check()
    lan.table = {HERE: OTHER}
    lan.presence.check()
    lan.presence.observe([])
    lan.table = {MOVED: OTHER}
    lan.closed = {MOVED}
    lan.presence.check()
    assert lan.presence.idle() == {}


def test_the_hardware_address_of_the_announcement_counts_before_the_table():
    lan = Lan()
    lan.table = {HERE: OTHER}
    lan.presence.observe([replace(_leg(), neighbor=HARDWARE.upper())])
    lan.presence.check()
    lan.presence.observe([])
    lan.table = {MOVED: HARDWARE}
    lan.closed = {MOVED}
    lan.presence.check()
    assert list(lan.presence.idle()) == ["phone"]


def test_a_phone_that_could_not_be_asked_keeps_its_finding():
    lan = Lan()
    lan.was_a_leg()
    lan.closed = {HERE}
    lan.presence.check()
    lan.now += CHECK_INTERVAL_S
    lan.presence._refused = lambda _host, _port: None
    lan.presence.check()
    assert lan.presence.idle() == {"phone": CHECK_INTERVAL_S}


def test_a_refusal_from_before_the_phone_came_back_is_not_kept():
    lan = Lan()
    lan.was_a_leg()

    def comes_back_and_leaves(_host, _port):
        lan.presence.observe([_leg()])
        lan.presence.observe([])
        return True

    lan.presence._refused = comes_back_and_leaves
    lan.presence.check()
    assert lan.presence.idle() == {}


def test_a_phone_that_has_just_announced_is_not_called_idle(tmp_path):
    agent = _agent(tmp_path)
    lan = Lan()
    lan.was_a_leg()
    lan.closed = {HERE}
    lan.presence.check()
    agent.__dict__["_phone_presence"] = lan.presence
    assert [p["name"] for p in agent.status_dict()["idle_phones"]] == ["phone"]
    agent.dynamic.announce(name="phone", host=PHONE_HOST, port=51999)
    assert agent.status_dict()["idle_phones"] == []


def test_only_a_refusal_counts_as_a_closed_port():
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as listening:
        listening.bind(("127.0.0.1", 0))
        port = listening.getsockname()[1]
        assert relay_port_refused("127.0.0.1", port, timeout_s=0.2) is False
        # Nothing for a running relay to forward.
        assert listening.recv(16) == b""
    assert relay_port_refused("127.0.0.1", port, timeout_s=2) is True


def test_a_router_with_no_socket_to_spare_still_asks_the_next_phone(monkeypatch, caplog):
    table = {HERE: HARDWARE, "127.0.0.1": OTHER}
    presence = PhonePresence(neighbours=lambda: table)
    real, refusals = socket.socket, [OSError(errno.EMFILE, "Too many open files")]

    def first_fails(*args):
        if refusals:
            raise refusals.pop()
        return real(*args)

    with real(socket.AF_INET, socket.SOCK_DGRAM) as closed:
        closed.bind(("127.0.0.1", 0))
        port = closed.getsockname()[1]
    here = DynamicLeg(name="next", label="next", host="127.0.0.1", port=port, expires_at=0.0)
    presence.observe([_leg(), here])
    presence.check()
    presence.observe([])
    monkeypatch.setattr("zippie.phone_presence.socket.socket", first_fails)
    presence.check()
    assert list(presence.idle()) == ["next"]
    assert "phone check has no socket" in caplog.text


def test_the_agent_publishes_the_finding_and_builds_nothing_from_it(tmp_path, lan):
    agent = _agent(tmp_path)
    agent.__dict__["_phone_presence"] = lan.presence
    lan.table = {PHONE_HOST: HARDWARE}
    agent.dynamic.announce(name="phone", host=PHONE_HOST, port=51999)
    agent.reconcile_dynamic_legs()
    lan.presence.check()
    assert agent.status_dict()["idle_phones"] == []

    agent.dynamic.withdraw("phone")
    before = [p.name for p in agent.paths if p.name != "phone"]
    agent.reconcile_dynamic_legs()
    lan.closed = {PHONE_HOST}
    lan.presence.check()
    status = agent.status_dict()
    assert status["idle_phones"] == [{"name": "phone", "age_s": 0.0}]
    assert HARDWARE not in str(status)
    assert [p.name for p in agent.paths] == before
    assert agent.dynamic.live() == [] and "phone" not in agent._transport_ids


def test_a_phone_that_left_by_choice_is_not_published_as_idle(tmp_path, lan):
    """The router does not probe or publish a phone that said off by choice (#522)."""
    agent = _agent(tmp_path)
    agent.__dict__["_phone_presence"] = lan.presence
    lan.table = {PHONE_HOST: HARDWARE}
    agent.dynamic.announce(name="phone", host=PHONE_HOST, port=51999)
    agent.reconcile_dynamic_legs()
    lan.presence.check()
    agent.dynamic.withdraw("phone", reason="off_by_choice")
    agent.reconcile_dynamic_legs()
    lan.closed = {PHONE_HOST}
    lan.asked.clear()
    lan.presence.check()
    status = agent.status_dict()
    assert status["idle_phones"] == []
    assert lan.asked == []
    reasons = {row["name"]: row["reason"] for row in status["withdrawn_legs"]}
    assert reasons.get("phone") == "off_by_choice"
