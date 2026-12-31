"""An agent restart leaves the engine and its legs alone (#806).

The real program runs here. One adapter lets go of it, as an agent that ends does,
and the next one takes it over.
"""

from __future__ import annotations

import json
import os
import signal
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest
from go_engine import free_port, go_binary, socket_path  # noqa: F401
from test_datapath_contract import FarEnd, data, wait_for, wireguard
from test_go_datapath_supervisor import alive

from zippie.datapath_port import LinkEndpoint, make_datapath
from zippie.go_datapath import GoEngine, _Control, end_left_engine

INIT = Path(__file__).resolve().parents[2] / "gl-mt3000" / "zippie.init"


@pytest.fixture()
def ends():
    legs = [FarEnd() for _ in range(3)]
    yield legs
    for leg in legs:
        leg.close()


@pytest.fixture()
def agents(go_binary, socket_path):  # noqa: F811
    """Adapters one after the other, on one port and one control socket."""
    port = free_port()
    running, pids = [], set()

    def start(**overrides):
        settings = {
            "socket_path": socket_path,
            "binary": go_binary,
            "outlive_agent": True,
            "poll_s": 0.05,
            "restart_delay_s": 0.05,
            "takeover_hold_s": 20.0,
            **overrides,
        }
        bond = make_datapath("go", ("127.0.0.1", port), go_engine=GoEngine(**settings))
        bond.port = port
        bond.taken = bond.take_over()
        thread = threading.Thread(target=bond.run, daemon=True)
        thread.start()
        running.append((bond, thread))
        wait_for("an engine that answers", lambda: bond._up)
        pids.add(bond._proc.pid)
        return bond

    def end(bond):
        """The agent goes. Nobody tells the engine."""
        thread = next(t for b, t in running if b is bond)
        bond.close()
        thread.join(timeout=5)
        assert not thread.is_alive()

    start.end = end
    yield start
    for bond, _ in running:
        end(bond)
    for pid in pids:
        if alive(pid):
            os.kill(pid, 9)


def leg(number, end, **fields):
    return LinkEndpoint(number, f"leg{number}", None, end.address, **fields)


def legs_of(socket_path):  # noqa: F811
    """What the engine itself says it runs: number, name and the socket's own port."""
    control = _Control(socket_path, 1.0)
    try:
        return {(x["path_id"], x["name"], x["port"]) for x in control.call("links")["links"]}
    finally:
        control.close()


def one_pass(bond, ends):
    """What one pass of the agent does with its legs."""
    for number, end in enumerate(ends):
        if number not in bond._links:
            bond.add_link(leg(number, end))
        bond.set_link_weight(number, 1)
        bond.set_link_health(number, True)
    bond.pass_complete()
    bond.send_keepalives()


@pytest.fixture()
def lists(monkeypatch):
    """The length of every leg list that any adapter sends."""
    sent = []
    call = _Control.call

    def recorded(self, cmd, **fields):
        if cmd == "sync_links":
            sent.append(len(fields["links"]))
        return call(self, cmd, **fields)

    monkeypatch.setattr(_Control, "call", recorded)
    return sent


def test_the_next_agent_finds_the_engine_with_its_legs(agents, ends, socket_path, lists):  # noqa: F811
    first = agents()
    wait_for("three legs", lambda: one_pass(first, ends) or len(first._links) == 3)
    before, pid = legs_of(socket_path), first._proc.pid
    assert len(before) == 3
    agents.end(first)
    assert alive(pid)
    lists.clear()

    second = agents()
    assert second._proc.pid == pid
    assert second.taken == {"leg0": 0, "leg1": 1, "leg2": 2}
    # The first ping is answered long before the agent has named a leg.
    second.set_reserves([])
    time.sleep(0.3)
    assert legs_of(socket_path) == before
    one_pass(second, ends)
    one_pass(second, ends)

    assert legs_of(socket_path) == before, "a leg was dialled again"
    assert lists and min(lists) == 3, "the engine was told of fewer legs than it had"


def test_packets_flow_while_no_agent_runs(agents, ends):
    first = agents()
    wait_for("three legs", lambda: one_pass(first, ends) or len(first._links) == 3)
    agents.end(first)
    with wireguard(first) as wg:
        for tag in range(20):
            wg.send(data(tag=tag))
            time.sleep(0.01)
    wait_for(
        "all of them at the far end",
        lambda: {p[4] for end in ends for p in end.payloads} >= set(range(20)),
    )


def test_an_agent_that_has_measured_nothing_yet_silences_no_leg(agents, ends):
    first = agents()
    wait_for("three legs", lambda: one_pass(first, ends) or len(first._links) == 3)
    agents.end(first)

    second = agents()
    for number, end in enumerate(ends):
        assert second.add_link(leg(number, end, weight=0))
        second.set_link_weight(number, 0)
        second.set_link_health(number, False)
    second.pass_complete()
    second.send_keepalives()
    with wireguard(second) as wg:
        for tag in range(20):
            wg.send(data(tag=tag))
            time.sleep(0.01)
    wait_for(
        "all of them at the far end",
        lambda: {p[4] for end in ends for p in end.payloads} >= set(range(20)),
    )


def test_a_leg_the_new_agent_does_not_want_goes_after_the_hold(agents, ends, socket_path):  # noqa: F811
    first = agents()
    wait_for("three legs", lambda: one_pass(first, ends) or len(first._links) == 3)
    agents.end(first)

    second = agents(takeover_hold_s=1.0)
    one_pass(second, ends[:2])
    assert len(legs_of(socket_path)) == 3
    wait_for(
        "the third leg to go",
        lambda: one_pass(second, ends[:2]) or len(legs_of(socket_path)) == 2,
    )


@pytest.mark.parametrize("change", ["setting", "program", "key"])
def test_an_engine_that_does_not_fit_is_replaced(agents, ends, go_binary, tmp_path, change):  # noqa: F811
    key = tmp_path / "bond.key"
    key.write_text("one")
    first = agents(auth_key_file=str(key))
    pid = first._proc.pid
    agents.end(first)

    other = {"auth_key_file": str(key)}
    if change == "setting":
        other["takeover_after_ms"] = 700
    elif change == "program":
        copy = tmp_path / "zippie-datapath"
        copy.write_bytes(go_binary.read_bytes() + b"\0")
        copy.chmod(0o755)
        other["binary"] = copy
    else:
        key.write_text("another")
    second = agents(**other)

    assert second.taken == {}
    assert second._proc.pid != pid
    assert not alive(pid)


def test_the_same_program_in_another_folder_is_taken_over(agents, go_binary, tmp_path):  # noqa: F811
    first = agents()
    pid = first._proc.pid
    agents.end(first)
    copy = tmp_path / "zippie-datapath"
    copy.write_bytes(go_binary.read_bytes())
    copy.chmod(0o755)
    assert agents(binary=copy)._proc.pid == pid


def test_an_engine_that_was_taken_over_is_replaced_when_it_dies(agents, ends):
    first = agents()
    agents.end(first)
    second = agents()
    pid = second._proc.pid
    os.kill(pid, 9)
    wait_for("another engine", lambda: second._proc is not None and second._proc.pid != pid)
    wait_for("three legs", lambda: one_pass(second, ends) or second.links_applied)


def test_an_engine_nobody_speaks_to_ends_by_itself(agents):
    first = agents(alone_s=1)
    pid = first._proc.pid
    time.sleep(1.5)
    assert alive(pid), "it ended although its agent asks it every moment"
    agents.end(first)
    wait_for("the engine to end", lambda: not alive(pid))


def _stop_service(record):
    """`stop` as the router runs it, with a `zippie down` of a package that knows
    nothing of a record: the rollback puts the old package back before it stops."""
    script = f"""
ZIPPIE_ENGINE_RECORD={record}
. {INIT}
logger() {{ :; }}
timeout() {{ :; }}
ps() {{ :; }}
stop_service
"""
    subprocess.run(["sh", "-c", script], check=True, timeout=20)


def test_a_stop_ends_the_engine_whatever_package_is_installed(agents, socket_path):  # noqa: F811
    first = agents()
    pid = first._proc.pid
    agents.end(first)
    _stop_service(first.record)
    assert not alive(pid)
    assert not socket_path.exists() and not first.record.exists()

    # The package that was put back starts an engine in the old way.
    old = agents(outlive_agent=False)
    assert old.engine == "go" and old._proc.pid != pid


def test_a_stop_spares_a_stranger_that_got_the_number(agents):
    first = agents()
    agents.end(first)
    stranger = subprocess.Popen(["sleep", "30"])
    try:
        born = first.record.read_text().split("\n", 1)[0].split()[1]
        first.record.write_text(f"{stranger.pid} {born}\n{{}}\n0\n")
        _stop_service(first.record)
        assert stranger.poll() is None
    finally:
        stranger.kill()
        stranger.wait()


def test_only_an_answer_lets_the_next_takeover_hold_the_route(agents):
    first = agents()
    assert not first.may_hold, "there was no takeover"
    agents.end(first)
    second = agents()
    assert second.may_hold
    agents.end(second)
    third = agents()
    assert not third.may_hold, "nothing answered since the last one"
    third.proven()
    agents.end(third)
    assert agents().may_hold


def test_a_program_replaced_on_disk_is_not_the_one_that_runs(agents, go_binary, tmp_path):  # noqa: F811
    """A deploy puts the new package in place while the old engine still runs."""
    program = tmp_path / "zippie-datapath"
    program.write_bytes(go_binary.read_bytes())
    program.chmod(0o755)
    first = agents(binary=program)
    pid = first._proc.pid
    program.unlink()
    program.write_bytes(go_binary.read_bytes() + b"\0")
    program.chmod(0o755)
    first.proven()
    agents.end(first)

    second = agents(binary=program)
    assert second.taken == {} and second._proc.pid != pid


def test_the_legs_are_asked_at_the_takeover(agents, ends):
    first = agents()
    wait_for("three legs", lambda: one_pass(first, ends) or len(first._links) == 3)
    agents.end(first)
    time.sleep(0.2)
    before = [end.probes for end in ends]
    second = agents()
    wait_for("a probe on each", lambda: all(e.probes > b for e, b in zip(ends, before)))
    wait_for("an answer", lambda: second.last_heard_s() is not None and second.last_heard_s() < 1)


AGENT = """
import sys, threading, time
from pathlib import Path
from zippie.datapath_port import LinkEndpoint, make_datapath
from zippie.go_datapath import GoEngine
sock, binary, port, *ends = sys.argv[1:]
engine = GoEngine(socket_path=Path(sock), binary=Path(binary), outlive_agent=True)
bond = make_datapath("go", ("127.0.0.1", int(port)), go_engine=engine)
bond.take_over()
threading.Thread(target=bond.run, daemon=True).start()
legs = [LinkEndpoint(n, f"leg{n}", None, ("127.0.0.1", int(p))) for n, p in enumerate(ends)]
told = False
while True:
    for leg in legs:
        if leg.path_id in bond._links or bond.add_link(leg):
            bond.set_link_weight(leg.path_id, 1)
            bond.set_link_health(leg.path_id, True)
    bond.pass_complete()
    bond.send_keepalives()
    if not told and len(bond._links) == len(legs):
        told = True
        print(bond._proc.pid, flush=True)
    time.sleep(0.05)
"""


class Stamped(list):
    """What reached the far end, and when."""

    def __init__(self):
        super().__init__()
        self.at = []

    def append(self, item):
        self.at.append(time.monotonic())
        super().append(item)


@pytest.mark.parametrize("how", [signal.SIGTERM, signal.SIGKILL])
def test_the_longest_gap_over_an_agent_restart(ends, go_binary, socket_path, how):  # noqa: F811
    """Whole agent processes, ended from outside, and a packet every 10 ms."""
    port = free_port()
    command = [sys.executable, "-c", AGENT, str(socket_path), str(go_binary), str(port)]
    command += [str(end.address[1]) for end in ends]
    folder = Path(__file__).resolve().parents[1]
    arrived, stop = {}, threading.Event()
    for end in ends:
        end.payloads = Stamped()

    def send():
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as wg:
            wg.connect(("127.0.0.1", port))
            number = 0
            while not stop.is_set():
                wg.send(b"\x04\0\0\0" + number.to_bytes(4, "big") + bytes(600))
                number += 1
                time.sleep(0.01)
        arrived["sent"] = number

    engine, agents = None, []
    try:
        agents.append(subprocess.Popen(command, cwd=folder, stdout=subprocess.PIPE))
        engine = int(agents[0].stdout.readline())
        ports = legs_of(socket_path)
        sender = threading.Thread(target=send)
        sender.start()
        try:
            time.sleep(0.5)
            os.kill(agents[0].pid, how)
            agents[0].wait()
            time.sleep(1)
            agents.append(subprocess.Popen(command, cwd=folder, stdout=subprocess.PIPE))
            assert int(agents[1].stdout.readline()) == engine
            time.sleep(0.5)
        finally:
            stop.set()
            sender.join()
        assert legs_of(socket_path) == ports
        got = {int.from_bytes(p[4:8], "big") for end in ends for p in end.payloads}
        missing = set(range(arrived["sent"])) - got
        assert not missing, f"{len(missing)} of {arrived['sent']} packets are lost"
        at = sorted(moment for end in ends for moment in end.payloads.at)
        longest = max(late - early for early, late in zip(at, at[1:]))
        print(f"longest gap {longest * 1000:.0f} ms, no agent for more than 1000 ms")
        assert longest < 0.5
    finally:
        for agent in agents:
            agent.kill()
            agent.wait()
            agent.stdout.close()
        if engine is not None and alive(engine):
            os.kill(engine, signal.SIGKILL)


def three_legs_left_behind(agents, ends):
    first = agents()
    wait_for("three legs", lambda: one_pass(first, ends) or len(first._links) == 3)
    pid = first._proc.pid
    agents.end(first)
    return first, pid


def test_the_setting_turned_off_ends_the_engine_that_was_left(agents, ends):
    """Off is what somebody sets in need, so it must work at once."""
    _, pid = three_legs_left_behind(agents, ends)
    old = agents(outlive_agent=False)
    assert not alive(pid)
    time.sleep(0.3)
    assert old.engine == "go" and old._up
    assert not old.record.exists()


@pytest.mark.parametrize("left", ["first line", "nothing", "no file"])
def test_an_engine_with_a_damaged_record_is_replaced(agents, ends, left):
    first, pid = three_legs_left_behind(agents, ends)
    if left == "no file":
        first.record.unlink()
    else:
        whole = first.record.read_text().splitlines()[0] + "\n"
        first.record.write_text(whole if left == "first line" else "")
    second = agents()
    assert not alive(pid)
    time.sleep(0.3)
    assert second.engine == "go" and second._up and second.taken == {}


def test_a_key_file_that_is_gone_does_not_leave_the_engine(agents, tmp_path):
    key = tmp_path / "bond.key"
    key.write_text("one")
    first = agents(auth_key_file=str(key))
    pid = first._proc.pid
    agents.end(first)
    key.unlink()
    bond = make_datapath(
        "go",
        ("127.0.0.1", first.port),
        go_engine=GoEngine(
            socket_path=first._engine.socket_path,
            binary=first._engine.binary,
            outlive_agent=True,
            auth_key_file=str(key),
        ),
    )
    assert bond.take_over() == {}
    assert not alive(pid)


def test_a_leg_that_moved_meanwhile_does_not_wait_for_the_hold(agents, ends, socket_path):  # noqa: F811
    first = agents()
    wait_for("two legs", lambda: one_pass(first, ends[:2]) or len(first._links) == 2)
    agents.end(first)

    second = agents(takeover_hold_s=60.0)
    moved = leg(0, ends[2])
    begun = time.monotonic()
    while not second.add_link(moved):
        second.pass_complete()
        assert time.monotonic() - begun < 2
        time.sleep(0.05)
    # The other one, which the agent has not named, stays.
    assert {name for _, name, _ in legs_of(socket_path)} == {"leg0", "leg1"}


def test_a_log_that_cannot_be_read_costs_no_engine(agents):
    bond = agents()
    pid = bond._proc.pid
    bond._log_path.unlink(missing_ok=True)
    bond._log_path.mkdir()
    time.sleep(0.4)
    bond._log_path.rmdir()
    assert bond.engine == "go" and bond._proc.pid == pid


def test_a_second_start_leaves_the_engine_of_a_running_agent(agents, socket_path):  # noqa: F811
    """`zippie once` beside the service, both without the setting. That engine ends with
    its agent, so it was not left by anybody."""
    first = agents(outlive_agent=False)
    pid = first._proc.pid
    end_left_engine(socket_path)
    assert alive(pid)
    first.record.write_text("no record")
    end_left_engine(socket_path)
    assert alive(pid) and first._up


HOLDER = """
import sys, threading
from pathlib import Path
from zippie.datapath_port import make_datapath
from zippie.go_datapath import GoEngine
engine = GoEngine(socket_path=Path(sys.argv[1]), binary=Path(sys.argv[2]), outlive_agent=True)
bond = make_datapath("go", ("127.0.0.1", int(sys.argv[3])), go_engine=engine)
bond.take_over()
threading.Thread(target=bond.run, daemon=True).start()
while not bond._up:
    pass
print(bond._proc.pid, flush=True)
sys.stdin.read()
"""


@pytest.mark.parametrize("setting", [True, False])
def test_an_engine_belongs_to_its_agent_while_that_one_runs(
    go_binary,  # noqa: F811
    socket_path,  # noqa: F811
    setting,
):
    port = free_port()
    holder = subprocess.Popen(
        [sys.executable, "-c", HOLDER, str(socket_path), str(go_binary), str(port)],
        cwd=Path(__file__).resolve().parents[1],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
    )
    engine = int(holder.stdout.readline())
    record = socket_path.with_suffix(".engine")
    try:
        before = record.read_text()
        second = make_datapath(
            "go",
            ("127.0.0.1", port),
            go_engine=GoEngine(
                socket_path=socket_path,
                binary=go_binary,
                outlive_agent=setting,
                restart_delay_s=0.05,
            ),
        )
        assert second.take_over() == {}
        runner = threading.Thread(target=second.run, daemon=True)
        runner.start()
        time.sleep(1)
        second.close()
        runner.join(5)
        assert alive(engine) and socket_path.exists() and record.read_text() == before

        # The agent goes, and only now is its engine left.
        holder.kill()
        holder.wait()
        end_left_engine(socket_path)
        assert not alive(engine)
    finally:
        holder.kill()
        holder.wait()
        holder.stdin.close()
        holder.stdout.close()
        if alive(engine):
            os.kill(engine, signal.SIGKILL)


def test_a_dry_run_ends_nothing(agents, socket_path, monkeypatch):  # noqa: F811
    first = agents()
    pid = first._proc.pid
    agents.end(first)
    monkeypatch.setenv("ZIPPIE_DRY_RUN", "1")
    end_left_engine(socket_path)
    assert alive(pid)


@pytest.mark.parametrize("engine", ["go", "python"])
def test_without_the_setting_the_agent_does_nothing_new(go_binary, tmp_path, engine):  # noqa: F811
    """Traced from the start to the stop (off_trace.py). The same trace of the version
    before this one was equal in every line when the two were run side by side."""
    here = Path(__file__).resolve()
    folder = tmp_path / "run"
    folder.mkdir()
    done = subprocess.run(
        [
            sys.executable,
            str(here.parent / "off_trace.py"),
            folder,
            go_binary,
            str(free_port()),
            engine,
        ],
        env={**os.environ, "PYTHONPATH": str(here.parents[1])},
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert done.returncode == 0, done.stderr
    trace = json.loads(done.stdout)
    assert trace["engine"] == engine
    assert any("route replace default" in line for line in trace["main"]), "it did not carry"
    ours = [ln for ln in trace["main"] + trace["thread"] if "datapath." in ln or "os.kill" in ln]
    started = [ln for ln in ours if " ENGINE " in ln]
    rest = [ln for ln in ours if ln not in started]
    if engine == "python":
        assert ours == []
    else:
        assert len(started) == 1 and started[0].endswith("-exit-on-stdin-close")
        assert rest == [
            "main os.kill N",
            "main os.remove DIR/datapath.sock",
            "thread socket.connect DIR/datapath.sock",
        ]
    assert not [name for name in trace["left"] if name.startswith("datapath")]
