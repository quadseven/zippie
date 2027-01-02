"""The judge starts a real engine beside the one in service, with two real home ends (#801).

judge_test.go judges made-up samples. Here the newcomer has to carry real packets."""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest
from go_engine import free_port, go_binary, judge_binary  # noqa: F401
from test_datapath_contract import wait_for
from test_two_versions_side_by_side import _Pair, _WireGuards, home_auth

from zippie.home_transport import HomeTransportConfig, build_home_transport

pytestmark = pytest.mark.skipif(sys.platform != "linux", reason="needs Linux port sharing")


@pytest.fixture(params=["open", "key"])
def service(request, go_binary, tmp_path_factory):  # noqa: F811
    """The engine in service with its home end, and the home end of the other colour."""
    folder = tmp_path_factory.mktemp("j")
    key = None
    if request.param == "key":
        key = folder / "bond.key"
        key.write_text("k" * 44, encoding="ascii")
        key.chmod(0o600)
    tunnel = _WireGuards()
    router_port, home_port = free_port(), free_port()
    old = _Pair(go_binary, folder, tunnel, router_port, home_port, key=key)
    far = build_home_transport(
        HomeTransportConfig(
            listen_addr=("127.0.0.1", home_port),
            local_addr=("127.0.0.1", free_port()),
            wg_server=tunnel.far.getsockname(),
            join="odd",
            **home_auth(key),
        )
    )
    thread = threading.Thread(target=far.run, daemon=True)
    thread.start()
    try:
        yield folder, old, far
    finally:
        far.stop()
        thread.join(timeout=5)
        far.close()
        old.close()
        tunnel.close()


def start_judge(judge, go_binary, old, record):  # noqa: F811
    return subprocess.Popen(
        [
            str(judge),
            f"-old-socket={old.control._path}",
            f"-old-pid={old.engine.pid}",
            f"-new-bin={go_binary}",
            f"-record={record}",
        ]
    )


def newcomer_of(judge) -> int:
    tasks = Path(f"/proc/{judge.pid}/task").glob("*/children")
    (pid,) = [int(word) for task in tasks for word in task.read_text().split()]
    return pid


def test_a_newcomer_stays_while_it_is_good(service, go_binary, judge_binary):  # noqa: F811
    folder, old, far = service
    record = folder / "record.json"
    judge = start_judge(judge_binary, go_binary, old, record)

    def agent_probes(seconds, until=lambda: False):
        end = time.monotonic() + seconds
        while time.monotonic() < end and not until():
            old.control.call("keepalives")
            time.sleep(0.2)

    try:
        wait_for("the newcomer at its home end", lambda: far.stats.received > 0)
        # Past the grace for a start (5 s) and the limit for a hang (2 s).
        agent_probes(9)
        assert judge.poll() is None, record.read_text()
        assert json.loads(record.read_text())["verdict"] == "in_progress"

        if not old.key:
            # The two ways back do not depend on the key, so each is shown once. A frozen
            # engine still takes connections and answers none. The hang limit is 2 s and
            # one question waits 1 s, so nothing else may be asked in the judging loop.
            os.kill(newcomer_of(judge), signal.SIGSTOP)
            frozen = time.monotonic()
            agent_probes(10, until=lambda: judge.poll() is not None)
            assert judge.poll() == 0
            assert time.monotonic() - frozen < 4.5
            assert json.loads(record.read_text())["reason"] == "hung"
            assert old.engine.poll() is None
            return
        far.stop()
        # An idle bond shows it only by its probes, one a second. The judge believes a
        # loss once it has twenty of them, so this takes longer than under traffic.
        agent_probes(30, until=lambda: judge.poll() is not None)
        assert judge.poll() == 0
        note = json.loads(record.read_text())
        assert (note["verdict"], note["service"]) == ("fail", "old")
        assert old.engine.poll() is None
    finally:
        judge.kill()
        judge.wait()


def test_a_newcomer_goes_when_the_engine_in_service_ends(service, go_binary, judge_binary):  # noqa: F811
    """It holds the port, so the agent could not start another engine."""
    folder, old, far = service
    judge = start_judge(judge_binary, go_binary, old, folder / "record.json")
    try:
        wait_for("the newcomer at its home end", lambda: far.stats.received > 0)
        newcomer = Path(f"/proc/{newcomer_of(judge)}/stat")
        old.kill()
        assert judge.wait(timeout=5) == 0
        assert not newcomer.exists()
    finally:
        judge.kill()
        judge.wait()
