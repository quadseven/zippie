"""Exercise the init boot hook against a local crontab and a fake uptime."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest
from test_rollback_rehearsal_does_not_restart import Router, _arm

INIT = Path(__file__).resolve().parents[2] / "gl-mt3000" / "zippie.init"
OTHER_JOB = "0 * * * * other-job\n"


class BootHarness:
    def __init__(self, path: Path) -> None:
        self.table = path / "tab"
        self.calls = path / "calls"
        self.safe_mode = path / "safe-mode"
        self.uptime = path / "uptime"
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

    # The missed minute is replaced by a check that cron runs every minute.
    other, catchup = hz.table.read_text().splitlines()
    assert other + "\n" == OTHER_JOB
    assert catchup.split()[:6] == ["*"] * 5 + [str(hz.init)]
    check = catchup.split()[6]
    hz.uptime.write_text("89.99 0.00\n")
    hz.run(check)
    assert hz.calls.read_text() == "start\n"

    hz.uptime.write_text("90.00 0.00\n")
    hz.run(check)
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


class RealRollback(Router):
    """The init script's boot hooks in front of the real rollback script."""

    def __init__(self, base: Path) -> None:
        super().__init__(base)
        installed = self.etc / "zippie" / "deploy-rollback.sh"
        self.script.rename(installed)
        installed.chmod(0o755)
        self.script = installed
        self.uptime = base / "uptime"
        self.init = base / "zippie.init"
        text = INIT.read_text().replace("/etc/", f"{self.etc}/")
        self.init.write_text(text.replace("/proc/uptime", str(self.uptime)))
        self.crontab.write_text(OTHER_JOB + f"5 4 * * * {installed}\n")

    def reboot(self) -> None:
        self.uptime.write_text("20.00 0.00\n")
        self._hook("boot")
        self.uptime.write_text("120.00 0.00\n")

    def cron_minute(self) -> list[str]:
        """Run what the table asks for each minute; return the agent's stops and starts."""
        for line in self.crontab.read_text().splitlines():
            if line.startswith("* * * * * "):
                self._hook(line.split()[6])
        calls = self.calls.read_text().splitlines()
        return [c for c in calls if c in ("agent stop", "agent start")]

    def _hook(self, name: str) -> None:
        source = f'start() {{ :; }}\n. "{self.init}"\n{name}\n'
        subprocess.run(["sh", "-c", source], env=self.env, check=False, timeout=25)


def test_the_line_the_deploy_arms_is_caught_after_a_boot(tmp_path):
    # #845: the boot hook must know the line as the deploy itself writes it.
    router = RealRollback(tmp_path)
    deploy = tmp_path / "deploy"
    deploy.mkdir()
    armed = _arm(deploy, "10")
    assert armed.returncode == 0, armed.stderr
    router.crontab.write_text(OTHER_JOB + armed.stdout.replace("/etc/", f"{router.etc}/"))

    router.reboot()

    assert router.cron_minute() == ["agent stop", "agent start"]
    assert router.crontab.read_text() == OTHER_JOB


def test_a_restore_killed_after_a_boot_is_tried_again_after_the_next(tmp_path):
    # #845: the power goes again while the catch-up is restoring. The rollback
    # must still be armed, for this boot and for the next one.
    router = RealRollback(tmp_path)
    router.reboot()
    cut = router.stubs / "timeout"
    Router._program(cut, 'kill -9 "$PPID"')
    assert router.cron_minute() == []
    assert "deploy-rollback.sh retry" in router.crontab.read_text()
    cut.unlink()

    router.reboot()

    assert router.cron_minute() == ["agent stop", "agent start"]
    assert router.crontab.read_text() == OTHER_JOB


def test_a_catch_up_that_overlaps_a_restore_leaves_it_alone(tmp_path):
    # #845: with the flash full the table keeps its every-minute line, so the
    # next minute comes while the first restore still waits for the agent.
    router = RealRollback(tmp_path)
    router.reboot()
    Router._program(router.stubs / "crontab", f'[ "$1" = -l ] || exit 1\ncat "{router.crontab}"')
    Router._program(router.stubs / "curl", "exit 1")
    next_minute = router.stubs / "next-minute"
    hook = f'start() {{ :; }}; . "{router.init}"; boot_rollback'
    Router._program(
        router.stubs / "sleep",
        f'[ "$1" = 90 ] && [ ! -e "{next_minute}" ] || exit 0\n'
        f"touch \"{next_minute}\"\nsh -c '{hook}'",
    )

    assert router.cron_minute() == ["agent stop", "agent start"]

    assert next_minute.exists()
    assert "another restore is still running" in router.calls.read_text()


def test_queued_boot_check_does_nothing_after_disarm(tmp_path):
    hz = BootHarness(tmp_path)
    hz.arm()
    hz.run("boot")
    hz.table.write_text(OTHER_JOB)
    hz.uptime.write_text("120.00 0.00\n")

    hz.run("boot_rollback")

    assert hz.calls.read_text() == "start\n"
