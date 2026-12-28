"""Tests for config-snapshot.sh revert and lan-guard.sh post-revert verification (#840).

Acceptance criteria of #840:
- Box 1 (reverted network/wireless applied once without touching crontab):
  `test_manual_revert_queues_pending_and_guard_applies_once`,
  `test_revert_union_network_and_wireless_applies_each_once`
- Box 2 (revert without network/wireless changes leaves network and wifi alone):
  `test_revert_without_network_or_wireless_changes_leaves_network_alone`
- Box 3 (failed file copy named in log, not counted; atomic restore + stale temp sweep):
  `test_unwritable_or_corrupt_restore_logged_not_counted_and_atomic`,
  `test_revert_sweeps_stale_temp_files_on_flash`
- Box 4 (guard applies its own revert in the same run and reports `revert worked` only after LAN passes):
  `test_guard_applies_own_revert_same_run_and_reports_worked_only_when_healthy`

Claim & signal hardening:
- Dead `pending.<pid>` reclaimed back to `pending` (and unioned if fresh `pending` exists):
  `test_dead_pid_pending_claim_reclaimed_and_unioned`
- Concurrent live `pending.<pid>` defers overlapping guard; concurrent manual revert survives:
  `test_live_apply_defers_overlapping_guard_and_preserves_concurrent_revert`
- `INT`/`TERM` traps exit immediately instead of continuing, keeping `pending.<pid>` for recovery:
  `test_sigterm_ends_script_and_preserves_pending_for_next_run`
- Octal-safe counter parsing in `dash` and fail-closed `$COUNT`:
  `test_leading_zero_and_corrupt_counters_safe_under_dash`
"""

from __future__ import annotations

import os
import re
import signal
import subprocess
import threading
import time
from pathlib import Path

from _shell_harness import resolve_carrying_lib

ROUTER_DIR = Path(__file__).resolve().parents[2] / "gl-mt3000"
SNAPSHOT_SCRIPT = ROUTER_DIR / "config-snapshot.sh"
GUARD_SCRIPT = ROUTER_DIR / "lan-guard.sh"
SNAPSHOT_FILES = ("network", "firewall", "dhcp", "wireless", "zippie.toml")


def _write_exec(path: Path, body: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body)
    path.chmod(0o755)
    return path


def _with_tmp_in(root: Path, script: Path) -> str:
    """The script with every path of the router's /tmp under the test's own folder."""
    return re.sub(r"(?<![\w/])/tmp/zippie-", str(root / "tmp" / "zippie-"), script.read_text())


class _RevertRig:
    """Isolated test rig rewriting router paths in config-snapshot.sh and lan-guard.sh."""

    def __init__(self, tmp_path: Path, *, corrupt_cp_target: str = ""):
        self.root = tmp_path
        self.etc_config = tmp_path / "etc" / "config"
        self.etc_zippie = tmp_path / "etc" / "zippie"
        self.snap_dir = self.etc_zippie / "known-good"
        self.pre_revert = tmp_path / "tmp" / "zippie-pre-revert"
        self.initd = tmp_path / "etc" / "init.d"
        self.bindir = tmp_path / "bin"
        self.calls = tmp_path / "service-calls.log"
        self.logged = tmp_path / "logger.log"
        self.crontab = tmp_path / "crontab"
        self.verdict = tmp_path / "lan-verdict"
        self.apply_pending = tmp_path / "tmp" / "zippie-snapshot-apply.pending"
        self.fails_file = tmp_path / "tmp" / "zippie-lan-guard.fails"
        self.reverts_file = tmp_path / "tmp" / "zippie-lan-guard.reverts"
        self.carrying_state = tmp_path / "carrying"

        for d in (
            self.etc_config,
            self.etc_zippie,
            self.snap_dir,
            self.initd,
            self.bindir,
            self.apply_pending.parent,
        ):
            d.mkdir(parents=True)
        self.crontab.write_text("*/2 * * * * /etc/zippie/lan-guard.sh\n")
        self.verdict.write_text("ok")
        self.carrying_state.write_text("yes")

        self.live_files: dict[str, Path] = {}
        for name in SNAPSHOT_FILES:
            live = self.etc_zippie / name if name == "zippie.toml" else self.etc_config / name
            (self.snap_dir / name).write_text(f"good-{name}\n")
            live.write_text(f"good-{name}\n")
            self.live_files[name] = live

        for svc in ("dnsmasq", "firewall", "zippie", "network"):
            _write_exec(self.initd / svc, f'#!/bin/sh\necho "{svc} $*" >> "{self.calls}"\nexit 0\n')
        _write_exec(self.bindir / "wifi", f'#!/bin/sh\necho "wifi $*" >> "{self.calls}"\nexit 0\n')
        _write_exec(self.bindir / "logger", f'#!/bin/sh\necho "$*" >> "{self.logged}"\n')
        _write_exec(self.bindir / "sleep", "#!/bin/sh\nexit 0\n")
        _write_exec(
            self.bindir / "crontab",
            f'#!/bin/sh\n[ "${{1:-}}" = -l ] && {{ cat "{self.crontab}"; exit 0; }}\necho "no crontab write" >&2; exit 99\n',
        )

        if corrupt_cp_target:
            real_cp = "/bin/cp" if Path("/bin/cp").exists() else "/usr/bin/cp"
            target_path = self.live_files[corrupt_cp_target]
            _write_exec(
                self.bindir / "cp",
                f'#!/bin/sh\nfor a in "$@"; do last="$a"; done\ncase "$last" in "{target_path}"*) printf "corrupt\\n" > "$last"; exit 0 ;; esac\nexec "{real_cp}" "$@"\n',
            )

        self.health = _write_exec(
            self.etc_zippie / "lan-health.sh",
            f'#!/bin/sh\n[ "$(cat "{self.verdict}")" = ok ] && {{ echo "healthy: stub"; exit 0; }}\necho "UNHEALTHY: stub"; exit 1\n',
        )

        self.snapshot = self.etc_zippie / "config-snapshot.sh"
        snap_src = _with_tmp_in(tmp_path, SNAPSHOT_SCRIPT)
        for old, new in (
            ("/etc/zippie/known-good", str(self.snap_dir)),
            ("/etc/zippie/lan-health.sh", str(self.health)),
            ("/etc/zippie/config-snapshot.sh", str(self.snapshot)),
            ("/etc/zippie/zippie.toml", str(self.live_files["zippie.toml"])),
            ("/etc/config/", f"{self.etc_config}/"),
            ("/etc/init.d/", f"{self.initd}/"),
        ):
            snap_src = snap_src.replace(old, new)
        _write_exec(self.snapshot, snap_src)

        carrying_lib = resolve_carrying_lib(
            tmp_path / "carrying-shim.sh", use_real=False, state_file=self.carrying_state
        )
        self.guard = self.etc_zippie / "lan-guard.sh"
        guard_src = _with_tmp_in(tmp_path, GUARD_SCRIPT)
        for old, new in (
            ("/etc/zippie/lan-health.sh", str(self.health)),
            ("/etc/zippie/config-snapshot.sh", str(self.snapshot)),
            ("/etc/zippie/carrying.sh", str(carrying_lib)),
        ):
            guard_src = guard_src.replace(old, new)
        _write_exec(self.guard, guard_src)

        self.env = {**os.environ, "PATH": f"{self.bindir}:{os.environ['PATH']}"}

    def diverge(self, *names: str) -> None:
        for name in names:
            self.live_files[name].write_text(f"broken-{name}\n")

    def run_revert(self) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["sh", str(self.snapshot), "revert"],
            capture_output=True,
            text=True,
            env=self.env,
            check=False,
            timeout=30,
        )

    def run_guard(self, times: int = 1) -> subprocess.CompletedProcess[str]:
        last = None
        for _ in range(times):
            last = subprocess.run(
                ["sh", str(self.guard)],
                capture_output=True,
                text=True,
                env=self.env,
                check=False,
                timeout=30,
            )
        assert last is not None
        return last

    def service_calls(self) -> list[str]:
        return (
            [ln.strip() for ln in self.calls.read_text().splitlines() if ln.strip()]
            if self.calls.exists()
            else []
        )

    def log_text(self) -> str:
        return self.logged.read_text() if self.logged.exists() else ""


def test_manual_revert_queues_pending_and_guard_applies_once(tmp_path):
    """AC1 (#840): manual revert queues /tmp pending without touching crontab; guard applies once."""
    rig = _RevertRig(tmp_path)
    rig.diverge("network")
    before_cron = rig.crontab.read_text()

    res = rig.run_revert()
    assert res.returncode == 0, res.stdout + res.stderr
    assert rig.live_files["network"].read_text() == "good-network\n"
    assert rig.service_calls() == []
    assert rig.apply_pending.read_text().strip() == "network"
    assert rig.crontab.read_text() == before_cron

    rig.run_guard(2)
    calls = rig.service_calls()
    assert calls.count("network reload") == 1
    assert calls.count("wifi reload") == 0
    assert calls.count("dnsmasq reload") == 1
    assert calls.count("firewall reload") == 1
    assert calls.count("zippie restart") == 1
    assert not rig.apply_pending.exists()
    assert list(rig.apply_pending.parent.glob("zippie-snapshot-apply.pending.*")) == []


def test_revert_union_network_and_wireless_applies_each_once(tmp_path):
    """AC1 (#840): a second manual revert changing wireless keeps pending network; both apply once."""
    rig = _RevertRig(tmp_path)
    rig.diverge("network")
    assert rig.run_revert().returncode == 0
    rig.diverge("wireless")
    assert rig.run_revert().returncode == 0
    assert set(rig.apply_pending.read_text().split()) == {"network", "wireless"}

    rig.run_guard(2)
    calls = rig.service_calls()
    assert calls.count("network reload") == 1
    assert calls.count("wifi reload") == 1
    assert calls.index("network reload") < calls.index("wifi reload")


def test_revert_without_network_or_wireless_changes_leaves_network_alone(tmp_path):
    """AC2 (#840): changing only dhcp/firewall reloads dnsmasq/firewall/zippie and skips network/wifi."""
    rig = _RevertRig(tmp_path)
    rig.diverge("dhcp", "firewall")

    res = rig.run_revert()
    assert res.returncode == 0, res.stdout + res.stderr
    assert not rig.apply_pending.exists()
    calls = rig.service_calls()
    assert "network reload" not in calls and "wifi reload" not in calls
    assert calls == ["dnsmasq reload", "firewall reload", "zippie restart"]


def test_unwritable_or_corrupt_restore_logged_not_counted_and_atomic(tmp_path):
    """AC3 (#840): unwritable/corrupt/ENOSPC restore is named in log, not counted, keeps prior file."""
    rig = _RevertRig(tmp_path)
    rig.diverge("dhcp", "firewall")
    rig.live_files["dhcp"].chmod(0o444)
    rig.etc_config.chmod(0o555)
    try:
        res = rig.run_revert()
    finally:
        rig.etc_config.chmod(0o755)
        rig.live_files["dhcp"].chmod(0o644)

    assert res.returncode != 0
    assert "restored 1 files" in res.stdout
    assert str(rig.live_files["dhcp"]) in (res.stderr + rig.log_text())

    rig2 = _RevertRig(tmp_path / "corrupt", corrupt_cp_target="firewall")
    rig2.diverge("firewall")
    res2 = rig2.run_revert()
    assert res2.returncode != 0
    assert "restored 4 files" in res2.stdout
    assert str(rig2.live_files["firewall"]) in (res2.stderr + rig2.log_text())

    rig3 = _RevertRig(tmp_path / "enospc")
    rig3.diverge("network")
    original = rig3.live_files["network"].read_text()
    real_cp = "/bin/cp" if Path("/bin/cp").exists() else "/usr/bin/cp"
    _write_exec(
        rig3.bindir / "cp",
        "#!/bin/sh\n"
        'for a in "$@"; do last="$a"; done\n'
        f'case "$last" in "{rig3.live_files["network"]}"*) printf "half" > "$last"; exit 1 ;; esac\n'
        f'exec "{real_cp}" "$@"\n',
    )
    res3 = rig3.run_revert()
    assert res3.returncode != 0
    assert rig3.live_files["network"].read_text() == original
    assert list(rig3.etc_config.glob("*.zippie-revert.*")) == []


def test_revert_sweeps_stale_temp_files_on_flash(tmp_path):
    """840-R8: crashed restore's *.zippie-revert.<deadpid> debris in /etc/config/ is swept."""
    rig = _RevertRig(tmp_path)
    (rig.etc_config / "network.zippie-revert.999999").write_text("half-")
    rig.diverge("network")

    assert rig.run_revert().returncode == 0
    assert list(rig.etc_config.glob("*.zippie-revert.*")) == []


def test_guard_applies_own_revert_same_run_and_reports_worked_only_when_healthy(tmp_path):
    """AC4 (#840): guard applies its own network revert in the SAME run; logs worked only if healthy."""
    rig = _RevertRig(tmp_path)
    rig.diverge("network")
    rig.verdict.write_text("fail")

    # 3 failing ticks -> guard reverts AND applies network in the SAME 3rd tick.
    rig.run_guard(3)
    assert rig.service_calls().count("network reload") == 1
    assert not rig.apply_pending.exists()
    assert "revert worked" not in rig.log_text()
    assert "revert did NOT restore LAN" in rig.log_text()

    # Second revert where network reload fixes the LAN -> same run logs `revert worked`.
    rig.diverge("network")
    _write_exec(
        rig.initd / "network",
        f'#!/bin/sh\necho "network $*" >> "{rig.calls}"\nprintf "ok" > "{rig.verdict}"\nexit 0\n',
    )
    rig.run_guard(3)
    assert rig.service_calls().count("network reload") == 2
    assert "revert worked" in rig.log_text()


def test_dead_pid_pending_claim_reclaimed_and_unioned(tmp_path):
    """A pending.<deadpid> left by a killed guard is moved back to pending and applied."""
    rig = _RevertRig(tmp_path)
    dead_claim = rig.apply_pending.parent / f"{rig.apply_pending.name}.999999"
    dead_claim.write_text("network\n")
    rig.apply_pending.write_text("wireless\n")

    rig.run_guard(1)
    calls = rig.service_calls()
    assert calls.count("network reload") == 1
    assert calls.count("wifi reload") == 1
    assert not dead_claim.exists()
    assert not rig.apply_pending.exists()


def test_a_failed_copy_does_not_hold_back_the_network_file_that_was_restored(tmp_path):
    """The note names only files that are the known-good ones, compared byte by byte.

    The network file is back, the firewall copy failed: clients still need the network applied.
    """
    rig = _RevertRig(tmp_path, corrupt_cp_target="firewall")
    rig.diverge("network", "firewall")
    rig.verdict.write_text("fail")
    rig.run_guard(3)
    assert rig.live_files["network"].read_text() == "good-network\n"
    assert rig.service_calls().count("network reload") == 1
    assert "LAN not verified" in rig.log_text()


def test_a_network_file_whose_copy_failed_is_not_applied(tmp_path):
    """The live file is then still the broken one; loading it again helps nobody."""
    rig = _RevertRig(tmp_path, corrupt_cp_target="network")
    rig.diverge("network")
    assert rig.run_revert().returncode != 0
    assert rig.live_files["network"].read_text() == "broken-network\n"
    assert not rig.apply_pending.exists()


def test_a_reused_process_number_does_not_stop_the_guard(tmp_path):
    """A killed run leaves pending.<pid>, and a long-lived service gets that number.

    Taken for a run at work, it would hold the guard back for as long as it lives.
    """
    rig = _RevertRig(tmp_path)
    other = subprocess.Popen(["/bin/sleep", "60"])
    try:
        claim = rig.apply_pending.with_name(f"{rig.apply_pending.name}.{other.pid}")
        claim.write_text("network\n")
        rig.run_guard()
        assert rig.service_calls().count("network reload") == 1
        assert not claim.exists()
        assert "already in progress" not in rig.log_text()
    finally:
        other.kill()
        other.wait()


def test_live_apply_defers_overlapping_guard_and_preserves_concurrent_revert(tmp_path):
    """Live pending.<pid> defers an overlapping guard; a concurrent manual revert survives."""
    rig = _RevertRig(tmp_path)
    rig.diverge("network")
    assert rig.run_revert().returncode == 0
    rig.verdict.write_text("fail")

    entered = tmp_path / "entered"
    release = tmp_path / "release"
    _write_exec(
        rig.initd / "network",
        "#!/bin/sh\n"
        f'echo "network $*" >> "{rig.calls}"\n'
        f'touch "{entered}"\n'
        f'while [ ! -f "{release}" ]; do /bin/sleep 0.05; done\n'
        f'printf "ok" > "{rig.verdict}"\n'
        "exit 0\n",
    )

    t = threading.Thread(target=rig.run_guard)
    t.start()
    try:
        deadline = time.monotonic() + 5.0
        while not entered.exists() and time.monotonic() < deadline:
            time.sleep(0.02)
        assert entered.exists()
        # Overlapping guard sees live pending.<pid> and defers instead of failing LAN check.
        rig.run_guard(1)
        # Concurrent manual revert for wireless writes fresh pending; must survive guard 1 finishing.
        rig.diverge("wireless")
        assert rig.run_revert().returncode == 0
    finally:
        release.touch()
        t.join(timeout=10)

    assert "already in progress; deferring LAN check" in rig.log_text()
    assert rig.apply_pending.exists() and "wireless" in rig.apply_pending.read_text()
    rig.run_guard(1)
    assert rig.service_calls().count("network reload") == 1
    assert rig.service_calls().count("wifi reload") == 1


def test_sigterm_ends_script_and_preserves_pending_for_next_run(tmp_path):
    """A trap on TERM ends the script promptly (does not continue) and keeps pending.<pid> for recovery."""
    rig = _RevertRig(tmp_path)
    rig.diverge("network")
    assert rig.run_revert().returncode == 0

    entered = tmp_path / "entered"
    _write_exec(
        rig.initd / "network",
        f'#!/bin/sh\necho "network $*" >> "{rig.calls}"\ntouch "{entered}"\n/bin/sleep 30\n',
    )

    proc = subprocess.Popen(
        ["dash", str(rig.guard)],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=rig.env,
        start_new_session=True,
    )
    deadline = time.monotonic() + 5.0
    while not entered.exists() and time.monotonic() < deadline:
        time.sleep(0.02)
    assert entered.exists()

    os.killpg(proc.pid, signal.SIGTERM)
    rc = proc.wait(timeout=5)
    assert rc != 0
    # Script stopped promptly: dnsmasq/firewall/zippie were NOT run after TERM.
    assert "dnsmasq reload" not in rig.service_calls()
    # Claim file pending.<pid> stayed on disk for recovery.
    claims = list(rig.apply_pending.parent.glob("zippie-snapshot-apply.pending.[0-9]*"))
    assert len(claims) == 1

    # Next guard run moves pending.<deadpid> back to pending and completes the apply.
    _write_exec(rig.initd / "network", f'#!/bin/sh\necho "network $*" >> "{rig.calls}"\nexit 0\n')
    rig.run_guard(1)
    assert rig.service_calls().count("network reload") == 2
    assert rig.service_calls().count("dnsmasq reload") == 1
    assert list(rig.apply_pending.parent.glob("zippie-snapshot-apply.pending*")) == []


def test_leading_zero_and_corrupt_counters_safe_under_dash(tmp_path):
    """840-R9: leading-zero counters do not fail octal math in dash; empty/RO COUNT fails closed."""
    rig = _RevertRig(tmp_path)
    rig.verdict.write_text("fail")
    rig.fails_file.write_text("08\n")
    rig.reverts_file.write_text("01\n")

    proc = subprocess.run(
        ["dash", str(rig.guard)],
        capture_output=True,
        text=True,
        env=rig.env,
        check=False,
        timeout=30,
    )
    assert proc.returncode == 0, proc.stderr
    assert "Illegal number" not in proc.stderr

    rig2 = _RevertRig(tmp_path / "ro")
    rig2.diverge("dhcp")
    rig2.verdict.write_text("fail")
    rig2.reverts_file.write_text("")
    rig2.reverts_file.chmod(0o444)
    try:
        rig2.run_guard(6)
    finally:
        rig2.reverts_file.chmod(0o644)
    assert rig2.log_text().count("reverting to known-good config") == 0


def _failing_reload(rig: _RevertRig, fails: int) -> None:
    """A network reload that fails that many times and works after that."""
    _write_exec(
        rig.initd / "network",
        f'#!/bin/sh\necho "network $*" >> "{rig.calls}"\n'
        f'printf ok > "{rig.verdict}"\n'
        f'[ "$(grep -c network "{rig.calls}")" -gt {fails} ]\n',
    )


def test_a_network_reload_that_fails_once_is_tried_again(tmp_path):
    rig = _RevertRig(tmp_path)
    rig.diverge("network")
    rig.verdict.write_text("fail")
    _failing_reload(rig, 1)
    rig.run_guard(3)
    assert rig.service_calls().count("network reload") == 2
    assert "revert worked" in rig.log_text()


def test_a_network_reload_that_keeps_failing_is_named_and_not_repeated_for_ever(tmp_path):
    """The old network runs on, so a healthy LAN is no proof of the revert."""
    rig = _RevertRig(tmp_path)
    rig.diverge("network")
    rig.verdict.write_text("fail")
    _failing_reload(rig, 99)
    rig.run_guard(3)
    assert "revert worked" not in rig.log_text()
    assert "the reload failed" in rig.log_text()
    # The second revert of the boot loads it again, though the file is in place
    # by now. After that the guard is out of reverts and lets it rest.
    for _ in range(4):
        rig.verdict.write_text("fail")
        rig.run_guard(3)
    assert rig.service_calls().count("network reload") == 6
    assert rig.service_calls().count("zippie restart") == 2


def test_a_queued_reload_that_fails_is_named_and_the_next_revert_loads_it(tmp_path):
    """A revert by hand leaves the note, and the guard applies it later."""
    rig = _RevertRig(tmp_path)
    rig.diverge("network")
    assert rig.run_revert().returncode == 0
    _failing_reload(rig, 3)
    # The old network still answers the check, so the LAN alone looks healthy.
    assert rig.run_guard().returncode != 0
    assert "the reload failed" in rig.log_text()
    assert rig.run_guard(2).returncode == 0
    assert rig.service_calls().count("network reload") == 3

    assert rig.run_revert().returncode == 0
    assert rig.run_guard().returncode == 0
    assert rig.service_calls().count("network reload") == 4
    rig.run_revert()
    assert not rig.apply_pending.exists()


def test_a_revert_says_when_it_could_not_keep_the_old_config(tmp_path):
    rig = _RevertRig(tmp_path)
    rig.diverge("network")
    rig.pre_revert.write_text("a file where the folder should be")
    result = rig.run_revert()
    assert rig.live_files["network"].read_text() == "good-network\n"
    assert "no copy kept of" in rig.log_text()
    assert "NOT fully kept" in result.stdout
