"""An agent that does not come back is replaced by the previous one (#806).

The shipped keeper with whole processes: two installed packages, each a small agent
that answers on the status page or fails, as its folder says.
"""

from __future__ import annotations

import contextlib
import http.client
import json
import os
import random
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
import urllib.request
from pathlib import Path

import pytest
from go_engine import free_port, go_binary, socket_path  # noqa: F401
from test_datapath_contract import FarEnd, wait_for
from test_engine_outlives_agent import Stamped, legs_of
from test_go_datapath_supervisor import alive

ROUTER = Path(__file__).resolve().parents[2] / "gl-mt3000"
KEEPER, INIT = ROUTER / "agent-keeper.sh", ROUTER / "zippie.init"
SETTING = "[policy]\nengine_outlives_agent = true\n"

AGENT = """
import http.server, json, os, sys, time
from pathlib import Path
here = Path(__file__).resolve().parents[1]
does = (here / "does").read_text().strip()
with open(os.environ["STARTS"], "a") as starts:
    print(here.name, os.getpid(), os.environ["ZIPPIE_CONFIG"], *sys.argv[1:], file=starts)
if does == "fails":
    sys.exit(1)
if does == "hangs":
    time.sleep(600)
if does == "breaks":
    # The real agent opens its page before it starts the transport.
    import threading
    threading.Timer(1.0, lambda: os._exit(1)).start()
if "ENGINE" in os.environ:
    # The shipped takeover, with three legs, as far as an engine sees an agent.
    import threading
    import zippie
    zippie.__path__.insert(0, os.environ["SHIPPED"])
    from zippie.datapath_port import LinkEndpoint, make_datapath
    from zippie.go_datapath import GoEngine
    port, *ends = map(int, os.environ["PORTS"].split())
    engine = GoEngine(
        socket_path=Path(os.environ["SOCKET"]), binary=Path(os.environ["ENGINE"]), outlive_agent=True
    )
    bond = make_datapath("go", ("127.0.0.1", port), go_engine=engine)
    bond.take_over()
    threading.Thread(target=bond.run, daemon=True).start()
    legs = [LinkEndpoint(n, f"leg{n}", None, ("127.0.0.1", p)) for n, p in enumerate(ends)]
    def work():
        while True:
            for leg in legs:
                if leg.path_id in bond._links or bond.add_link(leg):
                    bond.set_link_weight(leg.path_id, 1)
                    bond.set_link_health(leg.path_id, True)
            bond.pass_complete()
            bond.send_keepalives()
            time.sleep(0.05)
    threading.Thread(target=work, daemon=True).start()
    while len(bond._links) < len(legs):
        time.sleep(0.02)
class Page(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.end_headers()
        self.wfile.write(json.dumps({"pid": os.getpid(), "from": here.name}, indent=2).encode())
    def log_message(self, *a):
        pass
http.server.HTTPServer.allow_reuse_address = True
http.server.HTTPServer(("127.0.0.1", int(os.environ["PAGE"])), Page).serve_forever()
"""


def quiet_port():
    """Below the range that the kernel hands out, where another test run on the machine
    can have it before the agent does."""
    while True:
        port = random.randrange(20000, 32000)  # noqa: S311
        with socket.socket() as probe, contextlib.suppress(OSError):
            probe.bind(("127.0.0.1", port))
            return port


class Router:
    def __init__(self, folder, fake_clock=False, fast_sleep=False):
        self.folder, self.port, self.keeper = folder, quiet_port(), None
        self.fake_uptime = folder / "uptime" if fake_clock else None
        self.deadline_marks = folder / "deadlines" if fake_clock else None
        self.limit_marks = folder / "deadline-limits" if fake_clock else None
        self.poll_marks = folder / "polls" if fast_sleep else None
        self.keeper_script = KEEPER
        if fake_clock:
            source = KEEPER.read_text()
            real_clock = """now() {
  # Not `date`: the clock jumps when the router gets its time.
  read -r _up _ < /proc/uptime
  echo "${_up%%.*}"
}"""
            fake_clock_source = """now() {
  read -r _up _ < "${ZIPPIE_TEST_UPTIME_FILE}"
  echo "${_up%%.*}"
}"""
            assert source.count(real_clock) == 1, "keeper clock source changed"
            self.keeper_script = folder / "agent-keeper-test.sh"
            source = source.replace(real_clock, fake_clock_source, 1)
            mark_deadline = """test_mark_deadline() {
  _mark=$(cat "${ZIPPIE_TEST_DEADLINE_MARKS}")
  printf '%s\\n' "$((_mark + 1))" > "${ZIPPIE_TEST_DEADLINE_MARKS}.tmp"
  mv "${ZIPPIE_TEST_DEADLINE_MARKS}.tmp" "${ZIPPIE_TEST_DEADLINE_MARKS}"
}
"""
            first_limit = "limit=$(($(now) + FIRST_S))"
            assert source.count(first_limit) == 1, "keeper initial deadline changed"
            source = source.replace(first_limit, mark_deadline + first_limit, 1)
            for limit in (
                "limit=$(($(now) + FIRST_S))",
                "limit=$(($(now) + AWAY_S))",
            ):
                count = source.count(limit)
                assert count > 0, f"keeper deadline source changed: {limit}"
                source = source.replace(
                    limit,
                    f'{limit}\n  test_mark_deadline\n  echo x >> "${{ZIPPIE_TEST_LIMIT_MARKS}}"',
                    count,
                )
            next_limit = "_next=$(($(now) + AGAIN_S))"
            assert source.count(next_limit) == 1, "keeper retry deadline changed"
            source = source.replace(next_limit, f"{next_limit}\n  test_mark_deadline", 1)
            self.keeper_script.write_text(source)
            self.keeper_script.chmod(0o755)
            self.fake_uptime.write_text("100.0 0.0\n")
            self.deadline_marks.write_text("0\n")
            self.limit_marks.write_text("")
        self.live = self.package(folder / "live", "answers")
        self.saved = self.package(folder / "saved", "answers")
        (self.saved / "config").write_text(SETTING)
        (folder / "zippie.toml").write_text(SETTING)
        tools = folder / "bin"
        tools.mkdir()
        (tools / "logger").write_text(f'#!/bin/sh\nshift 2\necho "$*" >> {folder}/log\n')
        (tools / "logger").chmod(0o755)
        (tools / "python3").symlink_to(sys.executable)
        if fast_sleep:
            real_sleep = shutil.which("sleep")
            assert real_sleep is not None, "sleep binary not found"
            self.poll_marks.write_text("")
            (tools / "sleep").write_text(
                f'#!/bin/sh\necho x >> "{self.poll_marks}"\nexec "{real_sleep}" 0.05\n'
            )
            (tools / "sleep").chmod(0o755)
        self.env = {
            **os.environ,
            "PATH": f"{tools}:{os.environ['PATH']}",
            "PYTHONDONTWRITEBYTECODE": "1",
            "PAGE": str(self.port),
            "STARTS": str(folder / "starts"),
            "ZIPPIE_LIVE_ROOT": str(self.live),
            "ZIPPIE_LIVE_CONFIG": str(folder / "zippie.toml"),
            "ZIPPIE_SAVED": str(self.saved),
            "ZIPPIE_RUN_DIR": str(folder / "run"),
            "ZIPPIE_KEEPER_RUN": str(folder / "run"),
            "ZIPPIE_KEEPER": str(self.keeper_script),
            "ZIPPIE_ENGINE_RECORD": str(folder / "run" / "datapath.engine"),
            "ZIPPIE_ENV_FILE": str(folder / "env"),
            "ZIPPIE_STATUS_URL": f"http://127.0.0.1:{self.port}/api/status",
            "ZIPPIE_KEEPER_MARKER": str(folder / "state" / "used"),
            "ZIPPIE_AWAY_S": "6",
            "ZIPPIE_FIRST_S": "60",
            "ZIPPIE_STOP_S": "2",
            "ZIPPIE_AGAIN_S": "1",
        }
        if fake_clock:
            self.env["ZIPPIE_TEST_UPTIME_FILE"] = str(self.fake_uptime)
            self.env["ZIPPIE_TEST_DEADLINE_MARKS"] = str(self.deadline_marks)
            self.env["ZIPPIE_TEST_LIMIT_MARKS"] = str(self.limit_marks)

    @staticmethod
    def package(root, does):
        (root / "zippie").mkdir(parents=True)
        (root / "zippie" / "__init__.py").write_text("")
        (root / "zippie" / "__main__.py").write_text(AGENT)
        (root / "zippie" / "models.py").write_text("engine_outlives_agent: bool = False\n")
        (root / "does").write_text(does)
        return root

    def start(self):
        self.keeper = subprocess.Popen([str(self.keeper_script)], env=self.env)

    def page(self):
        try:
            with urllib.request.urlopen(self.env["ZIPPIE_STATUS_URL"], timeout=1) as answer:  # noqa: S310
                return json.load(answer)
        except (OSError, ValueError, http.client.HTTPException):
            return {}  # nobody there, or it ended in the middle of its answer

    def waits_for(self, name, not_pid=None, seconds=30):
        until = time.monotonic() + seconds
        while time.monotonic() < until:
            page = self.page()
            ours = str(page.get("pid")) in {pid for _, pid, *_ in self.starts()}
            if ours and page.get("from") == name and page["pid"] != not_pid:
                return page["pid"]
            time.sleep(0.02)
        raise AssertionError(f"{name} never answered; starts: {self.starts()}; log: {self.log()}")

    def settled(self, name):
        """One that has lived long enough to count as back, by the keeper's own clock."""
        pid = self.waits_for(name)
        wait_for(
            "the keeper's answer", lambda: f"({pid}) answers" in self.log() or time.sleep(0.02)
        )
        if self.fake_uptime is None:
            time.sleep(int(self.env["ZIPPIE_AWAY_S"]) + 1)
        else:
            self.advance_clock(int(self.env["ZIPPIE_AWAY_S"]) + 1)
        return pid

    def advance_clock(self, seconds):
        if self.fake_uptime is None:
            raise AssertionError("this router does not have a fake clock")
        uptime = int(float(self.fake_uptime.read_text().split()[0]))
        temporary = self.fake_uptime.with_suffix(".tmp")
        temporary.write_text(f"{uptime + seconds}.0 0.0\n")
        os.replace(temporary, self.fake_uptime)

    def deadline_mark(self):
        if self.deadline_marks is None:
            raise AssertionError("this router does not have deadline marks")
        return int(self.deadline_marks.read_text())

    def limit_mark(self):
        if self.limit_marks is None:
            raise AssertionError("this router does not have limit marks")
        return self.limit_marks.read_text().count("x")

    def wait_for_deadline_mark(self, previous, advances=1, seconds=5):
        wait_for(
            "the keeper to set its next deadline",
            lambda: self.deadline_mark() >= previous + advances or time.sleep(0.01),
            seconds,
        )

    def poll_mark(self):
        if self.poll_marks is None:
            raise AssertionError("this router does not have poll marks")
        return self.poll_marks.read_text().count("x")

    def wait_for_polls(self, count, seconds=5, min_seconds=0.0):
        start = self.poll_mark()
        earliest = time.monotonic() + min_seconds
        wait_for(
            f"{count} keeper poll cycles",
            lambda: (
                (self.poll_mark() >= start + count and time.monotonic() >= earliest)
                or time.sleep(0.01)
            ),
            seconds,
        )

    def waits_for_advancing(self, name, not_pid=None, seconds=30):
        """Wait for an agent to answer on a fake clock, advancing past retry delays."""
        until = time.monotonic() + seconds
        while time.monotonic() < until:
            page = self.page()
            starts = self.starts()
            ours = str(page.get("pid")) in {pid for _, pid, *_ in starts}
            if ours and page.get("from") == name and page["pid"] != not_pid:
                return page["pid"]
            if self.fake_uptime is not None and starts and not alive(int(starts[-1][1])):
                self.advance_clock(int(self.env["ZIPPIE_AGAIN_S"]))
            time.sleep(0.05)
        raise AssertionError(f"{name} never answered; starts: {self.starts()}; log: {self.log()}")

    def log_count_stays(self, phrase, count, seconds):
        until = time.monotonic() + seconds
        if self.poll_marks is not None:
            target_polls = self.poll_mark() + max(3, int(seconds) + 2)
            while time.monotonic() < until:
                if self.log().count(phrase) != count:
                    return False
                if self.poll_mark() >= target_polls:
                    return self.log().count(phrase) == count
                time.sleep(0.02)
            return self.log().count(phrase) == count
        while time.monotonic() < until:
            if self.log().count(phrase) != count:
                return False
            time.sleep(0.1)
        return self.log().count(phrase) == count

    def retry_after_failed_agent(self, ended_pid, name, deadline_before_end):
        """Check the failed retry's deadline with a fake clock."""
        wait_for("the first agent to end", lambda: f"({ended_pid}) ended" in self.log())
        self.wait_for_deadline_mark(deadline_before_end, advances=2)
        starts = len(self.starts())
        self.advance_clock(int(self.env["ZIPPIE_AGAIN_S"]))
        wait_for("the retry agent to start", lambda: len(self.starts()) > starts)
        remaining = int(self.env["ZIPPIE_AWAY_S"]) - int(self.env["ZIPPIE_AGAIN_S"])
        self.advance_clock(remaining - 1)
        assert self.log_count_stays("starting the previous", 0, seconds=2.1), (
            "previous agent started before the away window"
        )
        self.advance_clock(1)
        wait_for(
            "the previous agent fallback log",
            lambda: "starting the previous" in self.log(),
            5,
        )
        return self.waits_for(name, seconds=5)

    def retry_after_settled_agent(self, ended_pid, name, deadline_before_end, not_pid=None):
        """Advance to the first retry after a settled agent ends."""
        wait_for("the first agent to end", lambda: f"({ended_pid}) ended" in self.log())
        self.wait_for_deadline_mark(deadline_before_end, advances=2)
        self.advance_clock(int(self.env["ZIPPIE_AGAIN_S"]))
        return self.waits_for(name, not_pid=not_pid, seconds=10)

    def starts(self):
        path = self.folder / "starts"
        return [ln.split() for ln in path.read_text().splitlines()] if path.exists() else []

    def log(self):
        path = self.folder / "log"
        return path.read_text() if path.exists() else ""

    def init(self, command):
        """One function of the shipped init script, with procd and the tools stood in."""
        script = f"""
. {INIT}
procd_open_instance() {{ :; }}
procd_close_instance() {{ :; }}
procd_set_param() {{ echo "$*"; }}
timeout() {{ :; }}
ps() {{ for p in $AGENTS; do echo "$p root python3 -m zippie up"; done; }}
{command}
"""
        pids = " ".join(pid for _, pid, *_ in self.starts())
        return subprocess.run(
            ["sh", "-c", script],
            env={**self.env, "AGENTS": pids},
            capture_output=True,
            text=True,
            timeout=30,
        )

    def end(self):
        if self.keeper is not None:
            self.keeper.kill()
            self.keeper.wait()
        pids = {int(pid) for _, pid, *_ in self.starts()}
        last = self.folder / "run" / "keeper.agent"
        if last.exists() and last.read_text().strip():
            pids.add(int(last.read_text().split()[0]))  # may not have got as far as a line
        for pid in pids:
            with contextlib.suppress(ProcessLookupError):
                if alive(pid):
                    os.kill(pid, signal.SIGKILL)


@pytest.fixture()
def router(tmp_path):
    made = Router(tmp_path, fast_sleep=True)
    yield made
    made.end()


@pytest.fixture()
def fast_router(tmp_path):
    made = Router(tmp_path, fake_clock=True, fast_sleep=True)
    yield made
    made.end()


@pytest.fixture()
def real_sleep_fast_router(tmp_path):
    made = Router(tmp_path, fake_clock=True, fast_sleep=False)
    yield made
    made.end()


@pytest.mark.parametrize("fault", ["fails", "hangs", "breaks"])
def test_an_agent_that_does_not_come_back_is_replaced_by_the_previous(fast_router, fault):
    router = fast_router
    router.start()
    first = router.settled("live")
    (router.live / "does").write_text(fault)
    deadline_before_end = router.deadline_mark()
    os.kill(first, signal.SIGKILL)
    pid = router.retry_after_failed_agent(first, "saved", deadline_before_end)
    assert router.starts()[-1][2:] == [
        str(router.saved / "config"),
        "up",
        "--wifi-secrets",
        "/etc/zippie/wifi-secrets.json",
    ]
    # It stays, and the snapshot of the rollback lies where it lay.
    time.sleep(0.25)
    assert router.page()["pid"] == pid and (router.saved / "zippie").is_dir()
    assert not [s for s in router.starts()[:-1] if s[0] == "live" and alive(int(s[1]))]
    assert (router.folder / "state" / "used").read_text().count("\n") == 1


def test_going_back_to_the_previous_agent_is_no_cut(
    real_sleep_fast_router,
    go_binary,  # noqa: F811
    socket_path,  # noqa: F811
):
    """With the real engine, and a packet every 10 ms through all of it."""
    router = real_sleep_fast_router
    ends = [FarEnd() for _ in range(3)]
    for end in ends:
        end.payloads = Stamped()
    port = free_port()
    router.env.update(
        ENGINE=str(go_binary),
        SOCKET=str(socket_path),
        SHIPPED=str(Path(__file__).resolve().parents[1] / "zippie"),
        PORTS=" ".join(str(p) for p in [port, *(end.address[1] for end in ends)]),
    )
    record = socket_path.with_suffix(".engine")
    stop, sent = threading.Event(), []

    def send():
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as wg:
            wg.connect(("127.0.0.1", port))
            while not stop.is_set():
                wg.send(b"\x04\0\0\0" + len(sent).to_bytes(4, "big") + bytes(600))
                sent.append(1)
                time.sleep(0.01)

    sender = threading.Thread(target=send)
    engine = None
    try:
        router.start()
        first = router.settled("live")
        engine = int(record.read_text().split()[0])
        legs = legs_of(socket_path)
        sender.start()
        time.sleep(0.3)
        (router.live / "does").write_text("fails")
        deadline_before_end = router.deadline_mark()
        os.kill(first, signal.SIGKILL)
        router.retry_after_failed_agent(first, "saved", deadline_before_end)
        time.sleep(0.5)
        assert int(record.read_text().split()[0]) == engine and alive(engine)
        assert legs_of(socket_path) == legs and len(legs) == 3
    finally:
        stop.set()
        if sender.ident:
            sender.join()
        time.sleep(0.2)
        router.end()
        for end in ends:
            end.close()
        if engine is not None and alive(engine):
            os.kill(engine, signal.SIGKILL)
    got = {int.from_bytes(p[4:8], "big") for end in ends for p in end.payloads}
    assert len(sent) > 300 and set(range(len(sent))) <= got
    at = sorted(moment for end in ends for moment in end.payloads.at)
    longest = max(late - early for early, late in zip(at, at[1:]))
    print(f"longest gap {longest * 1000:.0f} ms, no agent for {router.env['ZIPPIE_AWAY_S']} s")
    assert longest < 0.5


def test_an_agent_that_comes_back_in_time_stays(fast_router):
    router = fast_router
    router.env["ZIPPIE_AWAY_S"] = "12"  # a busy machine starts it slowly
    router.env["ZIPPIE_FIRST_S"] = (
        "4"  # settling passes the first deadline before the process ends.
    )
    router.start()
    first = router.settled("live")
    deadline_before_end = router.deadline_mark()
    os.kill(first, signal.SIGKILL)
    router.retry_after_settled_agent(first, "live", deadline_before_end, not_pid=first)
    assert {name for name, *_ in router.starts()} == {"live"}


def test_an_answer_from_another_agent_does_not_count(fast_router):
    """A leftover agent holds the page, and the new one is judged by it."""
    router = fast_router
    router.env["ZIPPIE_FIRST_S"] = "4"
    other = Router.package(router.folder / "stranger", "answers")
    stranger = subprocess.Popen(
        [sys.executable, "-m", "zippie"],
        env={**router.env, "PYTHONPATH": str(other), "ZIPPIE_CONFIG": "none"},
        cwd=router.folder,
    )
    try:
        wait_for("the stranger's page", lambda: router.page().get("from") == "stranger")
        (router.live / "does").write_text("hangs")
        router.start()
        router.wait_for_deadline_mark(0)
        router.wait_for_polls(2)
        router.advance_clock(int(router.env["ZIPPIE_FIRST_S"]))
        wait_for(
            "the previous agent", lambda: router.starts()[-1][0] == "saved" or time.sleep(0.02)
        )
        assert "answers" not in router.log()
    finally:
        stranger.kill()
        stranger.wait()


@pytest.mark.parametrize("lacks", ["package", "setting", "code"])
def test_without_a_fitting_previous_agent_the_installed_one_is_tried_on(fast_router, lacks):
    router = fast_router
    router.env["ZIPPIE_FIRST_S"] = "4"
    if lacks == "package":
        (router.saved / "config").unlink()
    elif lacks == "setting":
        (router.saved / "config").write_text("[policy]\n")
    else:
        (router.saved / "zippie" / "models.py").write_text("")
    (router.live / "does").write_text("fails")
    router.start()
    router.wait_for_deadline_mark(0)
    router.advance_clock(int(router.env["ZIPPIE_FIRST_S"]))
    wait_for("the end of the first time", lambda: "trying on" in router.log() or time.sleep(0.02))
    (router.live / "does").write_text("answers")
    router.waits_for_advancing("live")
    assert {name for name, *_ in router.starts()} == {"live"}


def test_restart_agent_changes_the_agent_and_goes_back_to_the_installed_one(fast_router):
    router = fast_router
    router.env["ZIPPIE_FIRST_S"] = "4"
    (router.live / "does").write_text("fails")
    router.start()
    router.wait_for_deadline_mark(0)
    router.advance_clock(int(router.env["ZIPPIE_FIRST_S"]))
    old = router.waits_for("saved")
    (router.live / "does").write_text("answers")
    assert router.init("restart_agent").returncode == 0
    router.waits_for("live")
    assert not alive(old)


def test_restart_agent_without_a_keeper_does_nothing_and_says_so(router):
    done = router.init("restart_agent")
    assert done.returncode == 1 and "nothing was done" in done.stderr
    (router.folder / "run").mkdir()
    (router.folder / "run" / "keeper.pid").write_text(f"{os.getpid()}\n")
    assert router.init("restart_agent").returncode == 1


def test_a_stop_starts_no_other_agent_and_the_keeper_ends(router):
    router.env["ZIPPIE_AGAIN_S"] = "0"
    router.start()
    first = router.waits_for("live")
    agent_record = (router.folder / "run" / "keeper.agent").read_text()
    router.init("stop_service")
    router.wait_for_polls(5, min_seconds=1.0)
    assert (router.folder / "run" / "keeper.agent").read_text() == agent_record
    assert not alive(first) and len(router.starts()) == 1
    router.keeper.terminate()
    assert router.keeper.wait(timeout=6) == 0
    # Its files stay, or it could take away those of a keeper that starts right now.
    # A number that no longer runs is no keeper.
    assert (router.folder / "run" / "keeper.pid").read_text().split() == [str(router.keeper.pid)]
    assert "RUNS" not in router.init("keeper_runs && echo RUNS").stdout

    # And the mark of the stop does not outlive it.
    assert str(KEEPER) in router.init("start_service").stdout
    router.start()
    router.waits_for("live")


def test_the_end_of_the_keeper_is_the_end_of_its_agent(router):
    router.start()
    pid = router.waits_for("live")
    router.keeper.terminate()
    router.keeper.wait(timeout=6)
    wait_for("the agent to end", lambda: not alive(pid) or time.sleep(0.05))


@pytest.mark.parametrize(
    "config", ["[policy]\n", "[policy]\n# engine_outlives_agent = true\n", None]
)
def test_without_the_setting_procd_starts_the_agent_as_before(router, config):
    path = router.folder / "zippie.toml"
    path.unlink() if config is None else path.write_text(config)
    said = router.init("start_service").stdout
    assert "command /usr/bin/zippie up --wifi-secrets /etc/zippie/wifi-secrets.json" in said
    assert "keeper" not in said and "term_timeout" not in said
    router.init("stop_service")
    assert not (router.folder / "run").exists(), "the stop left something behind"


def test_the_deploy_installs_the_keeper():
    deploy = (ROUTER.parents[1] / "scripts" / "deploy-openwrt.sh").read_text()
    assert "agent-keeper.sh" in deploy.split("HELPER_SCRIPTS=(", 1)[1].split(")", 1)[0]


def test_a_keeper_that_was_killed_leaves_no_agent_in_the_way(router):
    """procd starts another keeper, and the agent of the first still has the page."""
    router.start()
    left = router.waits_for("live")
    router.keeper.kill()
    router.keeper.wait()
    assert alive(left)
    router.start()
    router.waits_for("live", not_pid=left)
    assert not alive(left)
    assert {name for name, *_ in router.starts()} == {"live"}


def test_an_outage_is_written_down_once(fast_router):
    """Neither answers: the line on flash is for the outage, not for every change."""
    router = fast_router
    router.env["ZIPPIE_FIRST_S"] = "4"
    (router.live / "does").write_text("fails")
    (router.saved / "does").write_text("fails")
    router.start()
    wait_for("the first live process", lambda: bool(router.starts()))
    router.wait_for_deadline_mark(0)
    router.advance_clock(int(router.env["ZIPPIE_FIRST_S"]) - 1)
    assert router.log_count_stays("starting the previous", 0, seconds=2.1)
    limits = router.limit_mark()
    router.advance_clock(1)
    wait_for("the first fallback", lambda: router.log().count("starting the previous") == 1, 10)
    wait_for(
        "the previous agent start after its fallback log",
        lambda: router.limit_mark() > limits,
        10,
    )
    router.advance_clock(int(router.env["ZIPPIE_AWAY_S"]) - 1)
    assert router.log_count_stays("starting the previous", 1, seconds=2.1)
    limits = router.limit_mark()
    router.advance_clock(1)
    wait_for(
        "the previous agent to fail",
        lambda: "the previous agent does not answer either" in router.log(),
        10,
    )
    wait_for(
        "the installed agent start after its transition log",
        lambda: router.limit_mark() > limits,
        10,
    )
    router.advance_clock(int(router.env["ZIPPIE_AWAY_S"]) - 1)
    assert router.log_count_stays("starting the previous", 1, seconds=2.1)
    limits = router.limit_mark()
    router.advance_clock(1)
    wait_for("the second fallback", lambda: router.log().count("starting the previous") == 2, 10)
    wait_for(
        "the previous agent start after its second fallback log",
        lambda: router.limit_mark() > limits,
        10,
    )
    assert (router.folder / "state" / "used").read_text().count("\n") == 1


def test_the_next_keeper_is_not_robbed_by_the_one_that_ends(router):
    """`restart`: procd may start the new one while the old one still ends."""
    router.env["ZIPPIE_AGAIN_S"] = "0"
    router.start()
    router.waits_for("live")
    old = router.keeper
    router.init("stop_service")
    old.terminate()
    assert str(KEEPER) in router.init("start_service").stdout
    router.start()
    try:
        old.wait(timeout=6)
        pid = router.waits_for("live")
        run = router.folder / "run"
        assert (run / "keeper.pid").read_text().split() == [str(router.keeper.pid)]
        assert (run / "keeper.agent").read_text().split()[0] == str(pid)
    finally:
        old.kill()
        old.wait()

    # And a stop reaches the keeper that runs, also when the file is gone.
    (run / "keeper.pid").unlink()
    agent_record = (run / "keeper.agent").read_text()
    starts = len(router.starts())
    router.init("stop_service")
    router.wait_for_polls(5, min_seconds=1.0)
    assert (run / "keeper.agent").read_text() == agent_record
    assert len(router.starts()) == starts


SAVED_CONFIG = "/opt/zippie-agent/zippie.deploy-rollback-set/config"


@pytest.mark.parametrize(
    "page, passes",
    [
        ({"pid": 7, "config_path": "/etc/zippie/zippie.toml"}, True),
        ({"pid": 7, "config_path": SAVED_CONFIG}, False),
        ({"pid": 7}, True),  # an older build does not say
        (None, True),
    ],
)
def test_a_deploy_does_not_take_the_previous_agent_for_the_new_one(page, passes):
    """With a config that stops the agent, the package is the same, and so is the
    fingerprint of the previous agent that answers in its place."""
    deploy = (ROUTER.parents[1] / "scripts" / "deploy-openwrt.sh").read_text()
    check = deploy.split("# BEGIN refuse_previous_agent\n", 1)[1].split("# END", 1)[0]
    answer = "false" if page is None else f"echo '{json.dumps(page)}'"
    script = f"""
set -euo pipefail
STATUS_URL=http://localhost REMOTE_ROOT=/opt/zippie-agent
ssh_run() {{ {answer}; }}
die() {{ echo "DIED $*"; exit 1; }}
{check}
refuse_previous_agent
echo goes on
"""
    done = subprocess.run(["bash", "-c", script], capture_output=True, text=True, timeout=20)
    assert (done.returncode == 0 and "goes on" in done.stdout) is passes, done.stdout + done.stderr


def test_a_deploy_asks_right_before_it_ends_the_rollback():
    """An agent may answer, pass, and end while the deploy goes on."""
    deploy = (ROUTER.parents[1] / "scripts" / "deploy-openwrt.sh").read_text()
    before, _ = deploy.split('say "disarming the rollback"', 1)
    assert before.rstrip().endswith("\nrefuse_previous_agent")
