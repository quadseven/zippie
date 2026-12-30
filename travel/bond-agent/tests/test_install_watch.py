"""The router watches an install by itself: it goes back, or it says that all is well."""

import os
import subprocess
import time
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "gl-mt3000" / "install-watch.sh"
WATCH = "* * * * * /etc/zippie/install-watch.sh"
CLOCK = "9 9 * * * /etc/zippie/deploy-rollback.sh"
OTHER = "* * * * * /etc/zippie/watchdog.sh"


class Router:
    def __init__(self, root: Path):
        self.root, self.tab = root, root / "tab"
        self.agent = self.route = self.internet = self.bond = self.restarted = True
        self.live = root / "opt/zippie-agent/zippie"
        self.kept = root / "opt/zippie-agent/zippie.deploy-rollback"
        for folder, text in ((self.live, "new"), (self.kept, "old")):
            folder.mkdir(parents=True)
            (folder / "agent.py").write_text(text)
        for folder in ("bin", "etc/zippie/state", "etc/init.d", "run/zippie"):
            (root / folder).mkdir(parents=True)
        (root / "etc/zippie/zippie.toml.deploy-rollback").write_text("old settings")
        (root / "etc/zippie/build.json").write_text("old name")
        self.tab.write_text(f"{OTHER}\n{CLOCK}\n")
        self.program("etc/init.d/cron", "exit 0")
        self.program("etc/zippie/deploy-rollback.sh", f"echo $ZIPPIE_ROLLBACK_REASON > {root}/back")
        self.program(
            "bin/crontab",
            f'if [ "$1" = -l ]; then test ! -e {root}/unread && cat {self.tab}; else cat > {self.tab}.n; mv {self.tab}.n {self.tab}; fi',
        )
        self.program("bin/logger", "exit 0")
        # Two processes that really run, so that each has a start time.
        self.program("bin/pgrep", f"cat {root}/agent")
        # With -I it goes over the uplink itself, without it over the bond if that has the route.
        self.program(
            "bin/ping",
            f'case "$*" in *"-I wlan0"*) test -e {root}/internet;; '
            f"*) test -e {root}/internet && test -e {root}/bond;; esac",
        )
        self.program("bin/ip", f"cat {root}/route")

    def program(self, name, text):
        path = self.root / name
        path.write_text(f"#!/bin/sh\n{text}\n")
        path.chmod(0o755)

    def run(self, *args, status_age=0):
        for name, there in (("bond", self.bond), ("internet", self.internet)):
            (self.root / name).touch() if there else (self.root / name).unlink(missing_ok=True)
        pid = os.getpid() if self.restarted else os.getppid()
        (self.root / "agent").write_text(f"{pid}\n" if self.agent else "")
        uplink = "default via 192.0.2.1 dev wlan0 metric 20\n"
        bond = "default dev pbz0 scope link metric 1\n"
        (self.root / "route").write_text((bond if self.route else "") + uplink)
        status = self.root / "run/zippie/status.json"
        status.touch()
        os.utime(status, (time.time() - status_age,) * 2)
        return subprocess.run(
            ["sh", SCRIPT, *args],
            env={
                "PATH": f"{self.root}/bin:{os.environ['PATH']}",
                "ZIPPIE_TEST_ROOT": str(self.root),
                "ZIPPIE_WATCH_WAIT": "0",
            },
            capture_output=True,
            text=True,
            timeout=20,
        )

    @property
    def went_back(self):
        return (self.root / "back").exists()


@pytest.fixture()
def router(tmp_path):
    found = Router(tmp_path)
    found.restarted = False
    assert found.run("arm").stdout.startswith("ok ")
    found.restarted = True
    assert WATCH in found.tab.read_text()
    return found


@pytest.mark.parametrize("fault", ["agent", "route", "bond", "stuck"])
def test_three_bad_minutes_go_back_without_anybody(router, fault):
    if fault != "stuck":
        setattr(router, fault, False)
    age = 200 if fault == "stuck" else 0
    for _ in range(2):
        router.run(status_age=age)
        assert not router.went_back
    router.run(status_age=age)
    assert (router.root / "back").read_text() == "install-watch\n"
    assert router.tab.read_text().splitlines() == [OTHER, CLOCK], "the watch ended itself"


def test_a_fault_that_comes_later_goes_back_too(router):
    for _ in range(20):
        router.run()
    # By then the deploy has removed its own copy and written the new name.
    (router.root / "etc/zippie/build.json").write_text("new name")
    subprocess.run(["rm", "-r", router.kept], check=True)
    (router.root / "etc/zippie/zippie.toml.deploy-rollback").unlink()
    router.agent = False
    for _ in range(3):
        router.run()
    assert router.went_back
    assert (router.kept / "agent.py").read_text() == "old"
    assert (router.root / "etc/zippie/zippie.toml.deploy-rollback").read_text() == "old settings"
    assert (router.root / "etc/zippie/build.json").read_text() == "old name"


def test_faults_that_come_and_go_go_back_at_the_eighth(router):
    for n in range(1, 9):
        router.route = False
        router.run()
        assert router.went_back == (n == 8)
        router.route = True
        if n < 8:
            router.run()


def test_an_uplink_that_is_away_says_nothing_about_the_install(router):
    router.route = router.internet = False
    for _ in range(12):
        router.run()
    assert not router.went_back
    assert CLOCK in router.tab.read_text(), "nor is it proof that all is well"


def test_four_good_minutes_take_the_clock_away_without_a_line_to_the_router(router):
    for _ in range(3):
        router.run()
    assert CLOCK in router.tab.read_text()
    router.run()
    assert router.tab.read_text().splitlines() == [OTHER, WATCH]


def test_after_an_hour_it_ends_and_leaves_nothing(router):
    for _ in range(60):
        router.run()
    assert router.tab.read_text().splitlines() == [OTHER]
    assert not (router.root / "etc/zippie/state/install-watch").exists()
    assert not (router.root / "opt/zippie-agent/zippie.install-watch").exists()
    assert not router.went_back


def test_it_waits_for_the_restart_and_ends_when_another_version_is_there(router):
    router.agent = False
    router.tab.write_text(router.tab.read_text() + "3 3 * * * /etc/zippie/restart-once.sh\n")
    for _ in range(5):
        router.run()
    assert not router.went_back
    router.tab.write_text(f"{OTHER}\n{WATCH}\n")
    (router.live / "agent.py").write_text("old")
    router.run()
    assert router.tab.read_text().splitlines() == [OTHER]
    assert not router.went_back


def test_without_a_whole_copy_it_does_not_arm(tmp_path):
    found = Router(tmp_path)
    (found.root / "etc/zippie/zippie.toml.deploy-rollback").unlink()
    done = found.run("arm")
    assert done.returncode == 1 and done.stdout.startswith("failed")
    assert WATCH not in found.tab.read_text()


def test_the_process_from_before_the_install_is_no_proof(router):
    # The line to the router went between the watch and the restart.
    router.restarted = False
    for _ in range(8):
        router.run()
    assert CLOCK in router.tab.read_text(), "the old process over the new files counted as good"
    router.restarted = True
    for _ in range(4):
        router.run()
    assert CLOCK not in router.tab.read_text()


def test_a_cron_table_that_cannot_be_read_is_not_emptied(router):
    before = router.tab.read_text()
    (router.root / "unread").touch()
    (router.root / "etc/zippie/state/install-watch").unlink()  # it wants to leave now
    router.run()
    assert router.tab.read_text() == before
    (router.root / "unread").unlink()
    router.run()
    assert router.tab.read_text().splitlines() == [OTHER, CLOCK], "it left at the next minute"


def test_the_release_changes_no_setting_of_the_radios():
    deploy = SCRIPT.parents[2] / "scripts/deploy-openwrt.sh"
    assert "uci set wireless" not in deploy.read_text(encoding="utf-8")


WATCHDOG = SCRIPT.with_name("watchdog.sh")


@pytest.mark.parametrize(("age", "tears_down"), [(30, False), (900, True), (None, True)])
def test_the_watchdog_stands_back_only_while_the_watch_runs(tmp_path, age, tears_down):
    for folder in ("bin", "keep", "tmp"):
        (tmp_path / folder).mkdir()
    for name, text in {
        "ping": "exit 1",
        "logger": f'echo "$*" >> {tmp_path}/log',
        "pgrep": "exit 1",
        "sleep": "exit 0",
        "ip": "echo default via 192.0.2.1 dev wlan0; echo default dev pbz0",
    }.items():
        (tmp_path / "bin" / name).write_text(f"#!/bin/sh\n{text}\n")
        (tmp_path / "bin" / name).chmod(0o755)
    (tmp_path / "init").write_text(f'#!/bin/sh\necho "$1" >> {tmp_path}/service\n')
    (tmp_path / "init").chmod(0o755)
    (tmp_path / "carrying.sh").write_text("any_leg_carrying() { return 0; }\n")
    state = tmp_path / "watch"
    if age is not None:
        state.touch()
        os.utime(state, (time.time() - age,) * 2)
    for _ in range(4):
        subprocess.run(
            ["sh", WATCHDOG],
            env={
                "PATH": f"{tmp_path}/bin:{os.environ['PATH']}",
                "ZIPPIE_WATCHDOG_PERSIST_DIR": str(tmp_path / "keep"),
                "ZIPPIE_WATCHDOG_TMP_DIR": str(tmp_path / "tmp"),
                "ZIPPIE_INITD": str(tmp_path / "init"),
                "ZIPPIE_CARRYING_LIB": str(tmp_path / "carrying.sh"),
                "ZIPPIE_INSTALL_WATCH": str(state),
            },
            timeout=20,
        )
    assert (tmp_path / "service").exists() == tears_down
    assert ("being watched" in (tmp_path / "log").read_text()) != tears_down


@pytest.mark.parametrize("left", [True, False])
def test_a_restart_leaves_no_default_route_on_a_dead_tunnel(tmp_path, left):
    script = SCRIPT.with_name("restart-once.sh").read_text(encoding="utf-8")
    start = script.index("for dev in $(ip route")
    part = script[start : script.index("done\n", start) + 5]
    assert script.index("zippie stop") < start < script.index("init.d/zippie start")
    routes = "echo default via 192.0.2.1 dev wlan0 metric 20"
    if left:
        routes += "; echo default dev pbz0 scope link metric 1"
    (tmp_path / "ip").write_text(
        f'#!/bin/sh\nif [ "$2" = show ]; then {routes}; else echo "$*" >> {tmp_path}/did; fi\n'
    )
    (tmp_path / "logger").write_text("#!/bin/sh\n")
    for name in ("ip", "logger"):
        (tmp_path / name).chmod(0o755)
    env = {"PATH": f"{tmp_path}:{os.environ['PATH']}"}
    subprocess.run(["sh", "-c", part], env=env, check=True, timeout=10)
    did = tmp_path / "did"
    assert (did.read_text() if did.exists() else "") == (
        "route del default dev pbz0\n" if left else ""
    )


def test_the_deploy_brings_the_watchdog_before_the_restart():
    deploy = (SCRIPT.parents[2] / "scripts/deploy-openwrt.sh").read_text(encoding="utf-8")
    first = deploy.index("restart-once.sh install-watch.sh watchdog.sh")
    assert first < deploy.index("install-watch.sh arm")
