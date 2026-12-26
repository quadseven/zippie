"""The rollback is rehearsed before every deploy without restarting the agent (#783).

The rehearsal used to be a full rollback, so each deploy interrupted the bond twice
within a minute: once to prove the rescue, once for the new code. These tests run the
real rollback script and the real arming function, with the router's paths moved into a
temporary folder.
"""

from __future__ import annotations

import os
import re
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[3]
DEPLOY = REPO / "scripts" / "deploy-openwrt.sh"
ROLLBACK = REPO / "travel" / "gl-mt3000" / "deploy-rollback.sh"
PACKAGE = REPO / "travel" / "bond-agent" / "zippie"
CONFIG = REPO / "travel" / "gl-mt3000" / "zippie.toml"


class Router:
    def __init__(self, base: Path):
        self.root = base / "opt"
        self.etc = base / "etc"
        self.calls = base / "calls"
        self.crontab = base / "crontab"
        self.stubs = base / "stubs"
        self.rollback_log = base / "rollback.log"
        self.live = self.root / "zippie"
        self.snapshot = self.root / "zippie.deploy-rollback"
        self.saved_config = self.etc / "zippie" / "zippie.toml.deploy-rollback"
        self.verdict = self.etc / "zippie" / "state" / "deploy-rollback.rehearsed"
        self.marker = self.etc / "zippie" / "state" / "deploy-rollback.fired"

        shutil.copytree(PACKAGE, self.live, ignore=shutil.ignore_patterns("__pycache__"))
        shutil.copytree(self.live, self.snapshot)
        (self.etc / "zippie").mkdir(parents=True)
        shutil.copy(CONFIG, self.saved_config)
        self.crontab.write_text("5 4 * * * /etc/other\n")

        stubs = self.stubs
        stubs.mkdir()
        self._program(stubs / "logger", f'echo "log $*" >> {self.calls}')
        self._program(stubs / "ip", "exit 0")
        self._program(stubs / "sleep", f'echo "sleep $1" >> {self.calls}')
        self._program(stubs / "curl", "printf '{\"pid\":1234}'")
        self._program(stubs / "pgrep", "exit 1")
        self._program(
            stubs / "crontab",
            f'if [ "$1" = -l ]; then cat {self.crontab}; '
            f"else cat > {self.crontab}.new; mv {self.crontab}.new {self.crontab}; fi",
        )
        (self.etc / "init.d").mkdir()
        self._program(self.etc / "init.d" / "zippie", f'echo "agent $1" >> {self.calls}')
        self._program(self.etc / "init.d" / "cron", "exit 0")
        # Not a symlink: that would lose the virtual environment and its TOML reader.
        self._program(stubs / "python3", f'exec {sys.executable} "$@"')
        self.env = {**os.environ, "PATH": f"{stubs}:{os.environ['PATH']}"}

        text = ROLLBACK.read_text(encoding="utf-8")
        text = text.replace("/opt/zippie-agent", str(self.root)).replace("/etc/", f"{self.etc}/")
        text, moved = re.subn(r"(?m)^LOG_FILE=.*$", f"LOG_FILE={self.rollback_log}", text)
        assert moved == 1
        self.script = base / "deploy-rollback.sh"
        self.script.write_text(text, encoding="utf-8")

    @staticmethod
    def _program(path: Path, body: str) -> None:
        path.write_text(f"#!/bin/sh\n{body}\n", encoding="ascii")
        path.chmod(0o755)

    def fire(self, *args: str) -> str:
        if args == ("rehearse",):
            with self.crontab.open("a") as table:
                table.write("9 9 * * * deploy-rollback.sh rehearse\n")
        subprocess.run(["sh", str(self.script), *args], env=self.env, check=False, timeout=25)
        return self.calls.read_text(encoding="utf-8")


@pytest.fixture()
def router(tmp_path):
    return Router(tmp_path)


def test_a_rehearsal_restores_and_checks_but_does_not_touch_the_agent(router):
    (router.live / "running.txt").write_text("the live package")
    calls = router.fire("rehearse")

    assert router.verdict.read_text().startswith("ok ")
    assert not [c for c in calls.splitlines() if c.startswith("agent")]
    assert (router.live / "running.txt").exists(), "the live package was replaced"
    assert sorted(p.name for p in router.root.iterdir()) == ["zippie", "zippie.deploy-rollback"]


def test_a_rehearsal_leaves_the_same_evidence_and_disarms_itself(router):
    calls = router.fire("rehearse")
    assert "fired reason=rehearsal" in router.marker.read_text()
    assert "log -t zippie-rollback" in calls
    assert router.crontab.read_text() == "5 4 * * * /etc/other\n"


def test_a_real_rollback_still_restores_and_restarts(router):
    (router.live / "agent.py").write_text("raise SystemExit('a bad deploy')\n")
    calls = router.fire()

    assert [c for c in calls.splitlines() if c.startswith("agent")] == ["agent stop", "agent start"]
    assert (router.live / "agent.py").read_text() == (PACKAGE / "agent.py").read_text()
    assert "fired reason=deploy" in router.marker.read_text()
    assert not router.verdict.exists()


def test_full_disk_still_activates_the_complete_snapshot(router):
    # #831: the installed and saved packages share a filesystem, so rollback
    # must not need room for a second full package to get the old one running.
    (router.live / "agent.py").write_text("raise SystemExit('a bad deploy')\n")
    Router._program(
        router.stubs / "cp",
        'if [ "$1" = -a ]; then mkdir -p "$3"; echo "No space left" >&2; exit 1; fi\n'
        'exec /bin/cp "$@"',
    )

    router.fire()

    assert (router.live / "agent.py").read_bytes() == (PACKAGE / "agent.py").read_bytes()


def test_failed_activation_puts_the_previous_live_package_back(router):
    # #831: fail the atomic move itself, not a copy that rollback no longer needs.
    installed = router.live / "agent.py"
    installed.write_text("installed = True\n")
    Router._program(
        router.stubs / "python3",
        f'case "$2" in *os.rename*) exit 1 ;; esac\nexec {sys.executable} "$@"',
    )

    calls = router.fire()

    assert installed.read_text() == "installed = True\n"
    assert router.snapshot.is_dir()
    assert not [line for line in calls.splitlines() if line.startswith("agent ")]
    assert "deploy-rollback.sh retry" in router.crontab.read_text()


def test_failed_start_keeps_the_rollback_armed_until_the_agent_answers(router):
    # #831: the first start can fail temporarily after a complete restore.
    init = router.etc / "init.d" / "zippie"
    Router._program(router.stubs / "curl", "exit 1")
    Router._program(init, f'echo "agent $1" >> {router.calls}\n[ "$1" != start ]')

    router.fire()

    assert "*/5 * * * *" in router.crontab.read_text()
    assert "deploy-rollback.sh retry" in router.crontab.read_text()
    assert router.live.is_dir()

    Router._program(init, f'echo "agent $1" >> {router.calls}')
    Router._program(router.stubs / "curl", "printf '{\"pid\":1234}'")
    router.fire()

    assert router.crontab.read_text() == "5 4 * * * /etc/other\n"


def test_retry_disarms_without_restarting_an_agent_that_now_answers(router):
    # #831: a slow startup may answer by the next retry without another stop.
    Router._program(router.stubs / "curl", "exit 1")
    router.fire()
    assert "sleep 90" in router.calls.read_text()
    assert "deploy-rollback.sh retry" in router.crontab.read_text()

    Router._program(router.stubs / "curl", "printf '{\"pid\":1234}'")
    calls = router.fire("retry")

    assert calls.splitlines().count("agent stop") == 1
    assert calls.splitlines().count("agent start") == 1
    assert "deploy-rollback.sh" not in router.crontab.read_text()


def test_retry_stops_restarting_after_three_unanswered_starts(router):
    # #831: leave the agent running after three attempts. A later response can
    # still clear the retry, but absence of one must not cause another restart.
    Router._program(router.stubs / "curl", "exit 1")
    router.fire()
    for _ in range(4):
        router.fire("retry")

    calls = router.calls.read_text().splitlines()
    assert calls.count("agent stop") == 3
    assert calls.count("agent start") == 3
    assert calls.count("sleep 90") == 3
    assert sum("leaving the agent running" in line for line in calls) == 1

    Router._program(router.stubs / "curl", "printf '{\"pid\":1234}'")
    assert router.fire("retry").splitlines().count("agent stop") == 3
    assert "deploy-rollback.sh" not in router.crontab.read_text()


@pytest.mark.parametrize("kills", [1, 3], ids=["killed-once", "killed-as-often-as-the-cap"])
def test_an_answer_from_the_agent_being_replaced_is_not_a_restore(router, kills):
    # #831: a run killed just before the stop leaves the bad agent running and
    # answering. That answer must not disarm the rollback, nor may runs that
    # never started the restored agent use up its restarts.
    router.crontab.write_text("5 4 * * * /etc/other\n9 9 * * * deploy-rollback.sh\n")
    before_stop = router.stubs / "timeout"
    Router._program(before_stop, 'kill -9 "$PPID"')
    for mode in ["", "retry", "retry"][:kills]:
        assert "agent stop" not in router.fire(*mode.split())
        assert "deploy-rollback.sh retry" in router.crontab.read_text()
    before_stop.unlink()

    calls = router.fire("retry").splitlines()

    assert [c for c in calls if c.startswith("agent ")] == ["agent stop", "agent start"]
    assert router.crontab.read_text() == "5 4 * * * /etc/other\n"


def test_a_retry_that_fires_during_a_restore_leaves_it_alone(router):
    # #831: the restore arms a five-minute retry and then takes longer than a
    # minute, so cron can fire that retry while the first run still waits.
    joined = router.stubs / "joined"
    Router._program(router.stubs / "curl", "exit 1")
    Router._program(
        router.stubs / "sleep",
        f'[ "$1" = 90 ] || exit 0\n[ -e "{joined}" ] && exit 0\n'
        f'touch "{joined}"\nsh "{router.script}" retry',
    )

    calls = router.fire().splitlines()

    assert joined.exists()
    assert calls.count("agent stop") == 1
    assert calls.count("agent start") == 1
    assert "deploy-rollback.sh retry" in router.crontab.read_text()
    assert router.fire("retry").splitlines().count("agent start") == 2, "the lock outlived its run"


def test_a_process_left_by_stop_does_not_hold_the_next_retry_back(router):
    # #831: a hung teardown child outlives its run and must not keep the lock.
    Router._program(router.stubs / "curl", "exit 1")
    left = router.stubs / "left"
    Router._program(
        router.etc / "init.d" / "zippie",
        f'echo "agent $1" >> {router.calls}\n'
        f'if [ "$1" = stop ] && [ ! -e "{left}" ]; then\n'
        f'  /bin/sleep 20 >/dev/null 2>&1 &\n  echo $! > "{left}"\nfi',
    )
    try:
        router.fire()
        assert router.fire("retry").splitlines().count("agent start") == 2
    finally:
        os.kill(int(left.read_text()), signal.SIGKILL)


def test_a_run_killed_while_it_waits_does_not_block_the_next_retry(router):
    # #831: the wait is a child process, and it lives on when its shell is killed.
    Router._program(router.stubs / "curl", "exit 1")
    waiting = router.stubs / "waiting"
    Router._program(
        router.stubs / "sleep",
        f'[ "$1" = 90 ] && [ ! -e "{waiting}" ] || exit 0\n'
        f'echo $$ > "{waiting}"\nkill -9 "$PPID"\nexec /bin/sleep 20',
    )
    first = subprocess.run(
        ["sh", str(router.script)],
        env=router.env,
        check=False,
        timeout=25,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        assert first.returncode == -signal.SIGKILL
        os.kill(int(waiting.read_text()), 0)  # the wait is still there
        assert router.fire("retry").splitlines().count("agent start") == 2
    finally:
        os.kill(int(waiting.read_text()), signal.SIGKILL)


def _pgrep_finds(router, pid):
    """pgrep names this process for as long as it runs; a zombie runs no more."""
    Router._program(
        router.stubs / "pgrep",
        f'[ -d /proc/{pid} ] && ! grep -q "^State:.*Z" /proc/{pid}/status && echo {pid}',
    )


def test_an_old_agent_that_cannot_be_killed_does_not_disarm_the_rollback(router):
    # #831: its answer is the replaced agent's, however often a retry asks.
    router.crontab.write_text("5 4 * * * /etc/other\n9 9 * * * deploy-rollback.sh\n")
    old = subprocess.Popen(["sleep", "60"])
    try:
        _pgrep_finds(router, old.pid)
        for mode in ("''", "retry", "retry", "retry"):
            refused = f'kill() {{ return 1; }}; set -- {mode}; . "{router.script}"'
            subprocess.run(["sh", "-c", refused], env=router.env, check=False, timeout=25)
            assert old.poll() is None
            assert "deploy-rollback.sh retry" in router.crontab.read_text()
    finally:
        old.kill()
        old.wait(timeout=2)
    before = router.calls.read_text().count("agent start")

    calls = router.fire("retry")

    assert calls.count("agent start") == before + 1, "refused kills used up the restarts"
    assert router.crontab.read_text() == "5 4 * * * /etc/other\n"


def test_failed_stop_kills_the_leftover_process_and_starts_anyway(router):
    # #831: the interrupted stop leaves a process, but may not suppress start.
    leftover = subprocess.Popen(["sleep", "30"])
    try:
        init = router.etc / "init.d" / "zippie"
        Router._program(init, f'echo "agent $1" >> {router.calls}\n[ "$1" != stop ]')
        _pgrep_finds(router, leftover.pid)

        calls = router.fire()

        assert "agent start" in calls
        assert leftover.wait(timeout=2) < 0
        assert "deploy-rollback.sh" not in router.crontab.read_text()
    finally:
        leftover.kill()
        leftover.wait(timeout=2)


def test_low_space_prunes_old_evidence_before_staging_the_restore(router):
    # #831: the oldest failed tree can be reclaimed before there is room to
    # stage the config. The newer old tree remains useful evidence.
    _failed_copies(router, "zippie.failed.900", "zippie.failed.31")
    oldest = router.root / "zippie.failed.900"
    Router._program(
        router.stubs / "df",
        f'echo "Filesystem 1024-blocks Used Available Capacity Mounted"\n'
        f'if [ -d "{oldest}" ]; then free=0; else free=256; fi\n'
        'echo "fixture 1024 0 $free 0% /"',
    )
    Router._program(
        router.stubs / "cp",
        f'if [ -d "{oldest}" ]; then exit 1; fi\nexec /bin/cp "$@"',
    )

    calls = router.fire()

    assert "agent start" in calls
    assert not oldest.exists()
    assert (router.root / "zippie.failed.31").is_dir()


def _refuse_flash_attempt_count(router):
    Router._program(
        router.stubs / "mv",
        'case "$*" in *state/deploy-rollback.attempts.new*) exit 1 ;; esac\nexec /bin/mv "$@"',
    )


def test_a_full_flash_counts_a_restart_in_temporary_storage(router):
    # #831: storage failure must not prevent startup, and a later retry this
    # boot must still observe the count.
    _refuse_flash_attempt_count(router)
    Router._program(router.stubs / "curl", "exit 1")

    assert "agent start" in router.fire()
    router.fire("retry")

    assert Path(f"{router.rollback_log}.attempts").read_text().strip() == "2"


def test_restore_starts_when_flash_refuses_staging_and_cron_bookkeeping(router):
    # #831: even with the persistent writes refused, a complete rollback pair
    # can be moved into place and started without writing another copy.
    router.crontab.write_text("5 4 * * * /etc/other\n9 9 * * * deploy-rollback.sh\n")
    _refuse_flash_attempt_count(router)
    Router._program(router.stubs / "cp", "exit 1")
    Router._program(router.stubs / "crontab", f'[ "$1" = -l ] || exit 1\ncat "{router.crontab}"')
    (router.live / "agent.py").write_text("raise SystemExit('a bad deploy')\n")

    calls = router.fire()

    assert "agent start" in calls
    assert (router.live / "agent.py").read_bytes() == (PACKAGE / "agent.py").read_bytes()
    assert router.saved_config.with_name("zippie.toml").read_bytes() == CONFIG.read_bytes()
    assert "deploy-rollback.sh" in router.crontab.read_text()


@pytest.mark.parametrize("cut_at", ["package-move", "after-stop"])
def test_real_rollback_arms_a_near_retry_before_an_interruption(router, cut_at):
    # #831: SIGKILL bypasses shell cleanup; a new invocation must finish the
    # restore on the short schedule after either of the destructive steps.
    router.crontab.write_text("5 4 * * * /etc/other\n9 9 * * * deploy-rollback.sh\n")
    if cut_at == "package-move":
        Router._program(
            router.stubs / "mv",
            f'if [ "$1" = "{router.live}" ]; then /bin/mv "$@" && kill -9 "$PPID"; '
            'else exec /bin/mv "$@"; fi',
        )
        interrupter = router.stubs / "mv"
    else:
        interrupter = router.stubs / "sleep"
        Router._program(interrupter, '[ "$1" != 2 ] || kill -9 "$PPID"')

    first = subprocess.run(["sh", str(router.script)], env=router.env, check=False, timeout=25)

    assert first.returncode == -signal.SIGKILL
    assert "*/5 * * * *" in router.crontab.read_text()
    assert "deploy-rollback.sh retry" in router.crontab.read_text()
    interrupter.unlink()
    Router._program(router.stubs / "sleep", "exit 0")
    Router._program(
        router.stubs / "curl",
        f"grep -q '^agent start$' \"{router.calls}\" || exit 1\nprintf '{{\"pid\":1234}}'",
    )

    calls = router.fire("retry")

    assert "agent start" in calls
    assert (router.live / "agent.py").read_bytes() == (PACKAGE / "agent.py").read_bytes()
    assert router.crontab.read_text() == "5 4 * * * /etc/other\n"


def test_failed_reload_after_disarm_puts_the_short_retry_back(router):
    # #831: crontab can accept the removal while the cron service rejects reload.
    router.crontab.write_text("5 4 * * * /etc/other\n9 9 * * * deploy-rollback.sh\n")
    Router._program(
        router.etc / "init.d" / "cron",
        f'grep -q deploy-rollback "{router.crontab}" || '
        f'{{ echo "reload failed after removal" >> "{router.calls}"; exit 1; }}',
    )

    calls = router.fire()

    assert "agent start" in calls and "reload failed after removal" in calls
    assert "deploy-rollback.sh retry" in router.crontab.read_text()
    Router._program(router.etc / "init.d" / "cron", "exit 0")
    assert router.fire("retry").splitlines().count("agent start") == 1
    assert router.crontab.read_text() == "5 4 * * * /etc/other\n"


def test_interrupted_rehearsal_does_not_clear_existing_arming(router):
    # #831: no cron job should be removed if rehearsal is killed while copying.
    armed = router.crontab.read_text() + (
        "9 9 * * * deploy-rollback.sh rehearse\n11 9 * * * deploy-rollback.sh\n"
    )
    router.crontab.write_text(armed)
    copied = router.stubs / "copy-started"
    Router._program(router.stubs / "cp", f'touch "{copied}"\nexec /bin/sleep 30')
    proc = subprocess.Popen(
        ["sh", str(router.script), "rehearse"], env=router.env, start_new_session=True
    )
    try:
        deadline = time.monotonic() + 10
        while not copied.exists() and time.monotonic() < deadline:
            time.sleep(0.02)
        assert copied.exists(), "rehearsal never reached the copy"
    finally:
        if proc.poll() is None:
            os.killpg(proc.pid, signal.SIGKILL)
        proc.wait(timeout=5)

    assert router.crontab.read_text() == armed


def test_bad_replacement_snapshot_keeps_the_previous_verified_pair(router):
    config = router.saved_config.with_name("zippie.toml")
    shutil.copy(CONFIG, config)
    # #831: the first verified package and config must survive a failed refresh.
    command = ["sh", str(router.script), "snapshot"]
    subprocess.run(command, env=router.env, check=True, timeout=25)
    (router.live / "agent.py").write_text("def invalid(:\n")
    config.write_text("[[invalid]\n")

    failed = subprocess.run(command, env=router.env, check=False, timeout=25)
    assert failed.returncode != 0

    router.fire()

    assert (router.live / "agent.py").read_bytes() == (PACKAGE / "agent.py").read_bytes()
    assert config.read_bytes() == CONFIG.read_bytes()


@pytest.mark.parametrize("missing", ["package", "config"])
def test_missing_live_snapshot_input_keeps_the_verified_pair(router, missing):
    # #831: a missing half of an existing install isn't an empty first install.
    config = router.saved_config.with_name("zippie.toml")
    shutil.copy(CONFIG, config)
    command = ["sh", str(router.script), "snapshot"]
    subprocess.run(command, env=router.env, check=True, timeout=25)
    if missing == "config":
        config.unlink()
    else:
        shutil.rmtree(router.live)

    failed = subprocess.run(command, env=router.env, check=False, timeout=25)
    assert failed.returncode != 0

    router.fire()

    assert (router.live / "agent.py").read_bytes() == (PACKAGE / "agent.py").read_bytes()
    assert config.read_bytes() == CONFIG.read_bytes()


def test_a_snapshot_that_cannot_run_fails_the_rehearsal(router):
    (router.snapshot / "agent.py").write_text("def broken(:\n")
    router.fire("rehearse")
    assert router.verdict.read_text().startswith("failed")


def test_a_config_the_agent_cannot_read_fails_the_rehearsal(router):
    router.saved_config.write_text("[[paths]\n")
    router.fire("rehearse")
    assert router.verdict.read_text().startswith("failed")


def test_a_first_install_has_nothing_to_restore_and_passes(router):
    shutil.rmtree(router.snapshot)
    router.saved_config.unlink()
    router.fire("rehearse")
    assert router.verdict.read_text().startswith("ok ")


def _failed_copies(router, *names):
    """Folders of earlier rollbacks, the first one the oldest."""
    for age, name in enumerate(reversed(names), start=1):
        copy = router.root / name
        copy.mkdir()
        (copy / "agent.py").write_text(name)
        os.utime(copy, (1_700_000_000 - age * 60,) * 2)


def _left(router):
    return {p.name for p in router.root.iterdir() if p.name.startswith("zippie.failed")}


def test_a_rollback_keeps_the_newest_two_failed_copies(router):
    _failed_copies(router, "zippie.failed.900", "zippie.failed.31", "zippie.failed.200")
    router.fire()
    left = _left(router)
    assert len(left) == 2
    assert "zippie.failed.200" in left, "the newest of the old ones stays"
    assert not left & {"zippie.failed.900", "zippie.failed.31"}


def test_a_rehearsal_clears_old_failed_copies_too(router):
    """Every install runs it, so the leftovers do not wait for a real rollback."""
    _failed_copies(router, "zippie.failed.9", "zippie.failed.8", "zippie.failed.7")
    router.fire("rehearse")
    assert _left(router) == {"zippie.failed.8", "zippie.failed.7"}
    assert router.live.is_dir() and router.snapshot.is_dir()


def test_only_names_the_rollback_made_itself_are_removed(router):
    others = ("zippie.failed", "zippie.failed.2x", "zippie.failed.keep", "zippie.failed.1.bak")
    _failed_copies(router, *others, "zippie.failed.5", "zippie.failed.4", "zippie.failed.3")
    router.fire("rehearse")
    assert _left(router) == {*others, "zippie.failed.4", "zippie.failed.3"}


@pytest.mark.parametrize("gap", [" ", "\n"], ids=["space", "newline"])
@pytest.mark.parametrize("mode", ["rehearse", "retry"])
def test_a_name_with_a_gap_never_becomes_a_second_path_to_remove(router, tmp_path, mode, gap):
    # #831: split at the gap, the name's second half is a path of its own,
    # relative to wherever cron runs the script.
    foreign = f"zippie.failed.77{gap}123456"
    _failed_copies(router, foreign, "zippie.failed.5", "zippie.failed.4", "zippie.failed.3")
    elsewhere = tmp_path / "cwd"
    (elsewhere / "123456").mkdir(parents=True)
    Router._program(router.stubs / "df", "echo head; echo 'fixture 1024 1024 0 100% /'")

    subprocess.run(
        ["sh", str(router.script), mode], env=router.env, cwd=elsewhere, check=False, timeout=25
    )

    assert (elsewhere / "123456").is_dir()
    assert foreign in {p.name for p in router.root.iterdir()}


def _arm(tmp_path: Path, *args: str) -> subprocess.CompletedProcess:
    """The deploy's own arming function against a crontab in a file."""
    function = re.search(
        r"^arm_rollback\(\) \{\n.*?^\}\n", DEPLOY.read_text(encoding="utf-8"), re.S | re.M
    )
    assert function, "arm_rollback is gone from the deploy"
    tab, stubs = tmp_path / "tab", tmp_path / "stubs"
    tab.touch()
    stubs.mkdir(exist_ok=True)
    Router._program(stubs / "crontab", f'if [ "$1" = -l ]; then cat {tab}; else cp "$1" {tab}; fi')
    text = function.group(0).replace("/etc/init.d/cron reload", "true")
    program = (
        'set -eu\ndie() { echo "$*" >&2; exit 1; }\nssh_run() { sh -c "$1"; }\n'
        f"{text}\narm_rollback {' '.join(args)}\ncat {tab}\n"
    )
    env = {**os.environ, "PATH": f"{stubs}:{os.environ['PATH']}"}
    return subprocess.run(["bash", "-c", program], env=env, capture_output=True, text=True)


def test_only_the_rehearsal_is_armed_with_the_word(tmp_path):
    rehearsal = _arm(tmp_path, "2", "rehearse")
    assert rehearsal.returncode == 0, rehearsal.stderr
    assert re.fullmatch(r"\d+ \d+ \* \* \* \S+/deploy-rollback\.sh rehearse\n", rehearsal.stdout)
    real = _arm(tmp_path, "10")
    assert real.returncode == 0, real.stderr
    assert re.fullmatch(r"\d+ \d+ \* \* \* \S+/deploy-rollback\.sh\n", real.stdout)


def test_the_deploy_rehearses_first_and_arms_the_real_one_for_the_change():
    code = "\n".join(
        line
        for line in DEPLOY.read_text(encoding="utf-8").splitlines()
        if not line.lstrip().startswith("#")
    )
    before, after = code.split('say "re-arming', 1)
    assert 'arm_rollback "${PRETEST_MIN}" rehearse' in before
    assert 'arm_rollback "${ROLLBACK_MIN}"\n' in after.split('say "copying package"', 1)[0]
    assert "rehearse" not in after.split('say "copying package"', 1)[0]
