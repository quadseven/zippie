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

    def run(self, *args: str) -> None:
        env = dict(
            os.environ,
            PATH=f"{self.bin}:{os.environ['PATH']}",
            ZIPPIE_BOOT_RECORD_DIR=str(self.keep),
            ZIPPIE_BOOT_RECORD_RAM=str(self.ram),
            ZIPPIE_BOOT_RECORD_PSTORE=str(self.pstore),
            ZIPPIE_BOOT_RECORD_UPTIME=str(self.uptime),
            ZIPPIE_BOOT_RECORD_BOOTSTATUS=str(self.bootstatus),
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


def test_the_deploy_ships_it_and_keeps_six_times_an_hour():
    deploy = DEPLOY.read_text()
    assert re.search(r"HELPER_SCRIPTS=\([^)]*\bboot-record\.sh", deploy)
    (line,) = re.findall(r"echo '(.*boot-record\.sh.*)'", deploy)
    assert len(line.split()[0].split(",")) == 6
    assert "boot-record" in re.search(r"CRON_OURS='(.*)'", deploy).group(1)
