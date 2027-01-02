"""After a pass the new engine belongs to the agent, as if it had started it (#801).

Real engines, the real judge with a short clock, and two real home ends."""

# The fixtures of other test files are parameters here.
# ruff: noqa: F811

from __future__ import annotations

import operator
import os
import signal
import subprocess
import sys
import threading
import time

import pytest
from go_engine import free_port, go_binary, judge_binary, socket_path  # noqa: F401
from test_datapath_contract import wait_for
from test_engine_outlives_agent import agents, alive, legs_of  # noqa: F401
from test_two_versions_side_by_side import _WireGuards

from zippie.go_datapath import _born
from zippie.home_transport import HomeTransportConfig, build_home_transport
from zippie.transport import LinkEndpoint

pytestmark = pytest.mark.skipif(sys.platform != "linux", reason="needs Linux port sharing")

# The trial takes 35 s: the judge believes a loss after twenty probes, one a second.
CLOCK = 0.05


@pytest.fixture()
def homes():
    """The home end in service and the one of the other colour, on one port."""
    tunnel, port, ends = _WireGuards(), free_port(), []
    for join in (None, "odd"):
        end = build_home_transport(
            HomeTransportConfig(
                listen_addr=("127.0.0.1", port),
                local_addr=("127.0.0.1", free_port()),
                wg_server=tunnel.far.getsockname(),
                join=join,
            )
        )
        thread = threading.Thread(target=end.run, daemon=True)
        thread.start()
        ends.append((end, thread))

    def stop(number):
        end, thread = ends[number]
        end.stop()
        thread.join(timeout=5)
        end.close()

    yield tunnel, port, lambda: stop(1)
    stop(0)
    stop(1)
    tunnel.close()


def one_pass(bond, port, legs=(0, 1)):
    for number in legs:
        if number not in bond._links:
            bond.add_link(LinkEndpoint(number, f"leg{number}", None, ("127.0.0.1", port)))
        bond.set_link_weight(number, 1)
        bond.set_link_health(number, True)
    bond.pass_complete()
    bond.send_keepalives()


class _Traffic:
    """Packets from the router's WireGuard, and an agent that goes through its legs."""

    def __init__(self, tunnel, port) -> None:
        self.tunnel, self.port, self.sent = tunnel, port, 0

    def flow(self, bond, seconds, until=lambda: False) -> bool:
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            if self.sent % 25 == 0:
                one_pass(bond, self.port)
            packet = self.sent.to_bytes(4, "big") + bytes(96)
            self.tunnel.near.sendto(packet, ("127.0.0.1", bond.port))
            self.sent += 1
            time.sleep(0.02)
            if until():
                return True
        return False

    def check_that_all_came_back(self) -> None:
        time.sleep(0.5)
        back = [self.tunnel.back[i] for i in sorted(self.tunnel.back)]
        assert len(back) >= self.sent - 2
        assert max(map(operator.sub, back[1:], back)) < 2, "the bond paused"


@pytest.fixture()
def passed(agents, homes, go_binary, judge_binary, socket_path, tmp_path):
    """An agent whose engine a judge has just replaced, and the packets through it."""
    tunnel, port, end_the_odd_home = homes
    agent, note = agents(), tmp_path / "trial.json"
    one_pass(agent, port)
    old = agent._proc.pid
    judge = subprocess.Popen(
        [
            str(judge_binary),
            f"-old-socket={socket_path}",
            f"-old-pid={old}",
            f"-new-bin={go_binary}",
            f"-record={note}",
            f"-engine-record={agent.record}",
            f"-clock={CLOCK}",
        ]
    )
    traffic = _Traffic(tunnel, port)

    def adopted():
        return agent._up and agent._proc is not None and agent._proc.pid != old

    try:
        assert traffic.flow(agent, 60, until=adopted), note.read_text()
        assert judge.wait(timeout=5) == 0
    finally:
        judge.kill()
        judge.wait()
    assert not alive(old)
    yield agent, traffic, end_the_odd_home


def test_the_agent_and_the_next_one_keep_the_new_engine(passed, agents, socket_path):
    first, traffic, end_the_odd_home = passed
    new, legs = first._proc.pid, legs_of(socket_path)
    traffic.flow(first, 3)
    assert len(legs) == 2 and legs_of(socket_path) == legs, "a leg was dialled again"
    traffic.check_that_all_came_back()

    # It opens a leg of its own, with no other engine to take a port from.
    one_pass(first, traffic.port, legs=(0, 1, 2))
    assert legs < legs_of(socket_path) and 2 in first._links

    agents.end(first)
    assert alive(new)
    legs = legs_of(socket_path)
    second = agents()
    assert second._proc.pid == new
    assert set(second.taken) == {"leg0", "leg1", "leg2"}
    assert legs_of(socket_path) == legs

    # The ordinary home end comes back. Its colour is the one a joiner refuses.
    end_the_odd_home()
    back = traffic.tunnel.back
    back.clear()
    assert traffic.flow(second, 20, until=lambda: len(back) >= 20), "deaf to an ordinary home end"


@pytest.fixture()
def handed_over(agents, go_binary, socket_path, tmp_path):
    """An agent with its engine, and a second engine that the record already names."""
    agent = agents(max_missed_polls=3, call_timeout_s=0.2)
    other = socket_path.with_name("other.sock")
    engine = subprocess.Popen(
        [
            str(go_binary),
            "-role=travel",
            f"-control-socket={other}",
            f"-local-port={free_port()}",
            "-exit-when-alone-for=60s",
        ],
        stderr=subprocess.DEVNULL,
    )
    wait_for("the second engine", other.exists)
    first, *rest = agent.record.read_text("utf-8").splitlines()
    words = [str(engine.pid), _born(engine.pid), *first.split()[2:]]
    agent.record.write_text("\n".join([" ".join(words), *rest]) + "\n", encoding="utf-8")
    yield agent, engine, other
    engine.kill()
    engine.wait()


def test_an_agent_that_gives_up_the_old_engine_starts_no_third(handed_over, socket_path):
    """The judge has written the record, and the old engine hangs before it is ended."""
    agent, engine, other = handed_over
    old = agent._proc.pid
    os.kill(old, signal.SIGSTOP)
    wait_for("the end of the old engine", lambda: not alive(old))
    os.replace(other, socket_path)
    wait_for("an engine that answers", lambda: agent._up)
    assert agent._proc.pid == engine.pid


def test_a_record_of_an_agent_that_is_gone_still_names_the_engine(handed_over, socket_path):
    """The agent restarted, and the judge had read the one before it."""
    agent, engine, other = handed_over
    first, *rest = agent.record.read_text("utf-8").splitlines()
    words = [*first.split()[:2], str(os.getpid()), "1"]  # this number, another start
    agent.record.write_text("\n".join([" ".join(words), *rest]) + "\n", encoding="utf-8")
    os.kill(agent._proc.pid, signal.SIGKILL)
    os.replace(other, socket_path)
    wait_for("the next engine", lambda: agent._proc and agent._proc.pid == engine.pid)
    assert agent.engine == "go"


def test_a_judge_that_is_faster_than_the_agent_costs_no_engine(
    handed_over, socket_path, monkeypatch
):
    """The record names the next engine after the agent looked and before it wrote."""
    agent, engine, other = handed_over
    look, looks = agent._successor, []

    def late():
        looks.append(1)
        return look() if len(looks) > 2 else None

    monkeypatch.setattr(agent, "_successor", late)
    os.kill(agent._proc.pid, signal.SIGKILL)
    wait_for("two looks", lambda: len(looks) >= 2)
    os.replace(other, socket_path)
    wait_for("the next engine", lambda: agent._proc and agent._proc.pid == engine.pid)
    assert agent.engine == "go"


def test_an_agent_does_not_write_over_the_successor(handed_over):
    agent, engine, _ = handed_over
    named = agent.record.read_text("utf-8")
    agent.proven()
    assert agent.record.read_text("utf-8") == named
