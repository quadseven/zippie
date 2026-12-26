"""Exercise the init boot hook against a local crontab and a fake uptime."""

from __future__ import annotations

import fcntl
import os
import subprocess
from pathlib import Path

import pytest

INIT = Path(__file__).resolve().parents[2] / "gl-mt3000" / "zippie.init"
OTHER_JOB = "0 * * * * other-job\n"


class BootHarness:
    def __init__(self, path: Path) -> None:
        self.table = path / "tab"
        self.calls = path / "calls"
        self.safe_mode = path / "safe-mode"
        self.uptime = path / "uptime"
        self.lock = path / "zippie-boot-rollback.lock"
        self.rollback = path / "deploy-rollback.sh"
        self.init = path / "zippie.init"
        self.crontab = path / "crontab"
        self.table.write_text(OTHER_JOB)
        self.calls.touch()
        self.uptime.write_text("0.00 0.00\n")
        self._program(
            self.crontab,
            f'if [ "$1" = -l ]; then cat "{self.table}"; '
            f'else cat > "{self.table}.new" && mv "{self.table}.new" "{self.table}"; fi',
        )
        self._program(self.rollback, f'echo "rollback $*" >> "{self.calls}"')
        self._program(path / "logger", "exit 0")
        self._program(path / "cron", "exit 0")
        self._program(path / "date", f'echo "date called" >> "{self.calls}"; exit 1')
        text = INIT.read_text()
        for original, replacement in (
            ("/etc/zippie/deploy-rollback.sh", self.rollback),
            ("/etc/init.d/zippie", self.init),
            ("/etc/init.d/cron", path / "cron"),
            ("/proc/uptime", self.uptime),
            ("/tmp/zippie-boot-rollback.lock", self.lock),  # noqa: S108 - replaced with pytest's private tmp_path before execution
        ):
            text = text.replace(original, str(replacement))
        self.init.write_text(text)
        self.env = dict(os.environ, PATH=f"{path}:{os.environ['PATH']}")
        self.env["ZIPPIE_SAFE_MODE_FILE"] = str(self.safe_mode)

    @staticmethod
    def _program(path: Path, script: str) -> None:
        path.write_text(f"#!/bin/sh\n{script}\n")
        path.chmod(0o755)

    def arm(self, mode: str = "") -> None:
        line = f"5 4 * * * {self.rollback}"
        if mode:
            line += f" {mode}"
        self.table.write_text(OTHER_JOB + line + "\n")

    def run(self, command: str) -> None:
        # rc.common's default boot calls start. The sourced init script can
        # override it. The harness records starts without invoking procd.
        source = (
            f'start() {{ echo start >> "{self.calls}"; }}\n'
            f'boot() {{ start "$@"; }}\n. "{self.init}"\n{command}\n'
        )
        subprocess.run(["sh", "-c", source], env=self.env, check=True, timeout=15)


@pytest.mark.parametrize("mode", ["", "retry"], ids=["fixed-deadline", "pending-retry"])
def test_boot_catches_a_missed_real_rollback_after_uptime_grace(tmp_path, mode):
    # #845: the original minute passed while powered off. The clock is not
    # usable, so the catch-up decision must come from boot uptime alone.
    hz = BootHarness(tmp_path)
    hz.arm(mode)
    hz.run("boot")

    assert hz.table.read_text() == OTHER_JOB + f"* * * * * {hz.init} boot_rollback {hz.rollback}\n"
    hz.uptime.write_text("89.99 0.00\n")
    hz.run("boot_rollback")
    assert hz.calls.read_text() == "start\n"

    hz.uptime.write_text("90.00 0.00\n")
    hz.run("boot_rollback")
    assert hz.calls.read_text() == "start\nrollback retry\n"


@pytest.mark.parametrize("mode", ["unarmed", "rehearse", "safe-mode"])
def test_boot_leaves_unrelated_or_held_entries_alone(tmp_path, mode):
    hz = BootHarness(tmp_path)
    if mode == "rehearse":
        hz.arm("rehearse")
    elif mode == "safe-mode":
        hz.arm()
        hz.safe_mode.touch()
    before = hz.table.read_text()

    hz.run("boot")

    assert hz.table.read_text() == before
    assert "rollback" not in hz.calls.read_text()


def test_boot_check_cannot_overlap_an_in_progress_restore(tmp_path):
    hz = BootHarness(tmp_path)
    hz.arm()
    hz.run("boot")
    hz.uptime.write_text("120.00 0.00\n")
    with hz.lock.open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        hz.run("boot_rollback")
    assert hz.calls.read_text() == "start\n"

    hz.run("boot_rollback")
    assert hz.calls.read_text() == "start\nrollback retry\n"


def test_queued_boot_check_does_nothing_after_disarm(tmp_path):
    hz = BootHarness(tmp_path)
    hz.arm()
    hz.run("boot")
    hz.table.write_text(OTHER_JOB)
    hz.uptime.write_text("120.00 0.00\n")

    hz.run("boot_rollback")

    assert hz.calls.read_text() == "start\n"
