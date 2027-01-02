"""The router keeps a word on why it started again, and its last log lines."""

from __future__ import annotations

import os
import re
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[3]
SCRIPT = REPO / "travel/gl-mt3000/boot-record.sh"
INIT = REPO / "travel/gl-mt3000/zippie.init"
DEPLOY = REPO / "scripts/deploy-openwrt.sh"


class Router:
    """The real script against files and commands of our own."""

    def __init__(self, tmp: Path):
        self.keep = tmp / "keep"
        self.ram = tmp / "ram"
        self.pstore = tmp / "pstore"
        self.bin = tmp / "bin"
        for folder in (self.keep, self.ram, self.pstore, self.bin):
            folder.mkdir()
        self.uptime = tmp / "uptime"
        self.bootstatus = tmp / "bootstatus"
        self.bootstatus.write_text("0\n")
        self.syslog = tmp / "syslog"
        self.running(4000)
        self.log(["first line", "last line"])
        self.stub("logger", f'echo "$@" >> "{self.syslog}"')
        self.carrying_sh = tmp / "carrying.sh"
        self.a_leg_carries(True)
        self.looks = 0

    def stub(self, name: str, body: str) -> None:
        path = self.bin / name
        path.write_text(f"#!/bin/sh\n{body}\n")
        path.chmod(0o755)

    def log(self, lines: list[str]) -> None:
        text = self.bin / "log.txt"
        text.write_text("".join(line + "\n" for line in lines))
        self.stub("logread", f'[ "$1" = -l ] || exit 1\ntail -n "$2" "{text}"')

    def running(self, seconds: int) -> None:
        self.uptime.write_text(f"{seconds}.12 100.00\n")

    def a_leg_carries(self, yes: bool) -> None:
        # The name and the meaning are those of gl-mt3000/carrying.sh.
        self.carrying_sh.write_text(f"any_leg_carrying() {{ return {0 if yes else 1}; }}\n")

    def on(self, day: str) -> None:
        self.stub("date", f'case "$*" in *%H*) echo {day}T12:00:00Z ;; *) echo {day} ;; esac')

    def saves(self, looks: int) -> int:
        """How many of these looks write last-lines. Each log is a new one."""
        written = 0
        for _ in range(looks):
            self.looks += 1
            self.log([f"look {self.looks}"])
            self.run("look")
            last = self.keep / "last-lines"
            written += last.exists() and last.read_text().endswith(f"look {self.looks}\n")
        return written

    def run(self, *args: str) -> None:
        env = dict(
            os.environ,
            PATH=f"{self.bin}:{os.environ['PATH']}",
            ZIPPIE_BOOT_RECORD_DIR=str(self.keep),
            ZIPPIE_BOOT_RECORD_RAM=str(self.ram),
            ZIPPIE_BOOT_RECORD_PSTORE=str(self.pstore),
            ZIPPIE_BOOT_RECORD_UPTIME=str(self.uptime),
            ZIPPIE_BOOT_RECORD_BOOTSTATUS=str(self.bootstatus),
            ZIPPIE_BOOT_RECORD_CARRYING=str(self.carrying_sh),
        )
        subprocess.run(["sh", str(SCRIPT), *args], env=env, check=True, timeout=20)

    def restart(self) -> None:
        """What a restart leaves: the kept files, and an empty RAM."""
        for path in self.ram.iterdir():
            path.unlink()
        self.running(40)
        self.run("boot")

    def boots(self) -> list[str]:
        path = self.keep / "boots.log"
        return path.read_text().splitlines() if path.exists() else []


@pytest.fixture
def router(tmp_path):
    return Router(tmp_path)


def test_a_boot_nobody_asked_for_says_that_nothing_told_the_reason(router):
    router.run("tick")
    router.restart()
    (line,) = router.boots()
    assert "reason=unknown" in line
    assert "power" in line
    assert "reason=unknown" in router.syslog.read_text()


def test_the_last_lines_before_the_boot_are_kept(router):
    router.run("tick")
    router.log(["a line of the new run"])
    router.restart()
    kept = (router.keep / "before-boot.1").read_text()
    assert "last line" in kept
    assert "a line of the new run" not in kept
    assert "uptime=4000" in kept.splitlines()[0]


def test_a_shutdown_that_was_asked_for_is_named_once(router):
    router.run("asked", "shutdown")
    router.restart()
    router.restart()
    first, second = router.boots()
    assert "reason=asked" in first and "shutdown" in first
    assert "reason=unknown" in second


def test_an_asked_restart_that_never_came_is_forgotten(router):
    router.run("asked", "a try")
    marker = router.keep / "boot-asked"
    old = marker.stat().st_mtime - 3600
    os.utime(marker, (old, old))
    router.run("tick")
    router.restart()
    assert "reason=unknown" in router.boots()[0]


def test_a_kernel_crash_is_named_and_its_text_kept_and_cleared(router):
    (router.pstore / "dmesg-ramoops-0").write_text("Kernel panic - not syncing\n")
    router.restart()
    assert "reason=kernel" in router.boots()[0]
    assert "Kernel panic" in (router.keep / "before-boot.1").read_text()
    assert not list(router.pstore.iterdir())


def test_the_hardware_watchdog_is_named_when_it_tells(router):
    router.bootstatus.write_text("32\n")
    router.restart()
    assert "reason=watchdog" in router.boots()[0]


def test_one_start_is_recorded_once(router):
    router.restart()
    router.run("boot")
    assert len(router.boots()) == 1


def test_a_tick_before_the_record_does_not_write_over_the_last_run(router):
    """cron starts before the service that writes the boot line."""
    router.run("tick")
    before = (router.keep / "last-lines").read_text()
    router.log(["a line of the new run"])
    router.running(30)
    router.run("tick")
    assert (router.keep / "last-lines").read_text() == before


def test_the_first_tick_adds_the_start_by_a_clock_that_is_set(router):
    router.restart()
    router.running(400)
    router.run("tick")
    router.run("tick")
    assert [line for line in router.boots() if "that start was at" in line] == router.boots()[1:]
    assert len(router.boots()) == 2


def test_what_is_kept_stays_small_and_private(router):
    router.log(["x" * 2000] * 500)
    for _ in range(45):
        router.run("tick")
        router.restart()
    assert len(router.boots()) <= 40
    names = sorted(path.name for path in router.keep.iterdir())
    assert names == ["before-boot.1", "before-boot.2", "before-boot.3", "boots.log"]
    for path in router.keep.iterdir():
        assert path.stat().st_size < 32_000
        assert path.stat().st_mode & 0o077 == 0


def test_the_service_records_at_boot_and_at_shutdown_and_never_waits_long():
    init = INIT.read_text()
    boot = re.search(r"^boot\(\) \{(.*?)^\}", init, re.DOTALL | re.MULTILINE).group(1)
    down = re.search(r"^shutdown\(\) \{(.*?)^\}", init, re.DOTALL | re.MULTILINE).group(1)
    assert "boot_record boot" in boot and boot.index("boot_record") < boot.index("start ")
    assert "boot_record asked" in down and down.index("boot_record") < down.index("stop")
    helper = re.search(r"^boot_record\(\) \{(.*?)^\}", init, re.DOTALL | re.MULTILINE).group(1)
    assert re.search(r'timeout \d+ "\$BOOT_RECORD"', helper)


def test_a_look_writes_nothing_while_a_leg_carries(router):
    router.restart()
    assert router.saves(looks=3) == 0


def test_the_last_lines_of_a_router_without_a_connection_are_kept(router):
    router.run("tick")
    router.restart()
    router.a_leg_carries(False)
    router.running(4100)
    router.log(["the supply sagged"])
    router.run("look")
    router.restart()
    kept = (router.keep / "before-boot.1").read_text()
    assert "the supply sagged" in kept
    assert "uptime=4100" in router.boots()[-1]


def test_each_time_without_a_connection_saves_ten_times_at_most(router):
    router.restart()
    router.a_leg_carries(False)
    assert router.saves(looks=12) == 10
    router.a_leg_carries(True)
    router.run("look")
    router.a_leg_carries(False)
    assert router.saves(looks=12) == 10


def test_a_connection_that_comes_and_goes_saves_a_hundred_times_a_day_at_most(router):
    router.restart()

    def flapping(times: int) -> int:
        written = 0
        for _ in range(times):
            router.a_leg_carries(False)
            written += router.saves(looks=10)
            router.a_leg_carries(True)
            router.run("look")
        return written

    router.on("2026-01-01")
    assert flapping(11) == 100
    router.on("2026-01-02")
    assert flapping(1) == 10


def test_a_look_before_the_record_does_not_write_over_the_last_run(router):
    router.run("tick")
    before = (router.keep / "last-lines").read_text()
    router.a_leg_carries(False)
    assert router.saves(looks=2) == 0
    assert (router.keep / "last-lines").read_text() == before


def test_a_look_and_a_tick_in_the_same_minute_do_not_share_a_file(router):
    """cron starts both at once. Here the tick runs while the look is writing."""
    router.restart()
    router.a_leg_carries(False)
    once = router.bin / "once"
    router.stub(
        "dd",
        f'cat > "${{1#of=}}"\n[ -e "{once}" ] || {{ : > "{once}"; sh "{SCRIPT}" tick; }}',
    )
    router.run("look")
    assert once.exists()
    assert (router.keep / "last-lines").read_text().endswith("last line\n")
    assert sorted(path.name for path in router.keep.iterdir()) == ["boots.log", "last-lines"]


def test_a_look_without_the_shared_question_does_nothing(router):
    router.restart()
    router.carrying_sh.unlink()
    assert router.saves(looks=2) == 0


def test_the_look_asks_the_shared_question():
    """One answer to "does a leg carry" for every script on the router."""
    assert "any_leg_carrying()" in (SCRIPT.parent / "carrying.sh").read_text()
    assert ":-/etc/zippie/carrying.sh}" in SCRIPT.read_text()


def test_the_deploy_ships_it_and_keeps_six_times_an_hour():
    deploy = DEPLOY.read_text()
    assert re.search(r"HELPER_SCRIPTS=\([^)]*\bboot-record\.sh", deploy)
    (line,) = re.findall(r"echo '(.*boot-record\.sh tick.*)'", deploy)
    assert len(line.split()[0].split(",")) == 6
    assert "boot-record" in re.search(r"CRON_OURS='(.*)'", deploy).group(1)


def test_the_deploy_looks_every_minute():
    (line,) = re.findall(r"echo '(.*boot-record\.sh look.*)'", DEPLOY.read_text())
    assert line.split()[:5] == ["*"] * 5
