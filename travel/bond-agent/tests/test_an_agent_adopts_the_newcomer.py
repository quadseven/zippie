"""After a pass the new engine belongs to the agent, as if it had started it (#801).

Real engines, the real judge with a short clock, and two real home ends."""

# The fixtures of other test files are parameters here.
# ruff: noqa: F811

from __future__ import annotations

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


def test_the_agent_and_the_next_one_keep_the_new_engine(
    agents,
    homes,
    go_binary,
    judge_binary,
    socket_path,
    tmp_path,
):
    tunnel, port, end_the_odd_home = homes
    first = agents()
    one_pass(first, port)
    old = first._proc.pid
    judge = subprocess.Popen(
        [
            str(judge_binary),
            f"-old-socket={socket_path}",
            f"-old-pid={old}",
            f"-new-bin={go_binary}",
            f"-record={tmp_path / 'trial.json'}",
            f"-engine-record={first.record}",
            f"-clock={CLOCK}",
        ]
    )
    sent, adopted = 0, None
    try:
        end = time.monotonic() + 60
        while time.monotonic() < end and (adopted is None or time.monotonic() < adopted + 3):
            if sent % 25 == 0:
                one_pass(first, port)
            tunnel.near.sendto(sent.to_bytes(4, "big") + bytes(96), ("127.0.0.1", first.port))
            sent += 1
            time.sleep(0.02)
            if adopted is None and first._proc and first._proc.pid != old and first._up:
                adopted = time.monotonic()
                before = legs_of(socket_path)
        assert adopted, (tmp_path / "trial.json").read_text()
        assert judge.wait(timeout=5) == 0
    finally:
        judge.kill()
        judge.wait()
    time.sleep(0.5)
    new = first._proc.pid
    assert not alive(old) and alive(new)
    assert len(before) == 2 and legs_of(socket_path) == before, "a leg was dialled again"
    back = [tunnel.back[i] for i in sorted(tunnel.back)]
    assert len(back) >= sent - 2
    assert max(b - a for a, b in zip(back, back[1:])) < 2

    # It opens a leg of its own, with no other engine to take a port from.
    one_pass(first, port, legs=(0, 1, 2))
    assert before < legs_of(socket_path) and 2 in first._links

    agents.end(first)
    assert alive(new)
    legs = legs_of(socket_path)
    second = agents()
    assert second._proc.pid == new
    assert set(second.taken) == {"leg0", "leg1", "leg2"}
    assert legs_of(socket_path) == legs

    # The ordinary home end comes back. Its colour is the one a joiner refuses.
    end_the_odd_home()
    tunnel.back.clear()
    end = time.monotonic() + 20
    while time.monotonic() < end and len(tunnel.back) < 20:
        one_pass(second, port)
        for _ in range(10):
            tunnel.near.sendto(sent.to_bytes(4, "big") + bytes(96), ("127.0.0.1", second.port))
            sent += 1
            time.sleep(0.02)
    assert len(tunnel.back) >= 20, "the engine is deaf to an ordinary home end"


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


def test_an_agent_does_not_write_over_the_successor(handed_over):
    agent, engine, _ = handed_over
    named = agent.record.read_text("utf-8")
    agent.proven()
    assert agent.record.read_text("utf-8") == named
