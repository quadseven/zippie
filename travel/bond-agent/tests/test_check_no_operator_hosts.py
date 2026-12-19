"""Tests for scripts/check-no-operator-hosts.sh."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
SCRIPT = ROOT / "scripts" / "check-no-operator-hosts.sh"

# Built via concatenation so no disallowed IP or host literal enters the file.
PINNED_IP = "10." + "20.0.1"
PINNED_HOST = "example-home." + "invalid"
DISALLOWED_TEN = "10." + "13.0.7"
DISALLOWED_CGNAT = "100." + "93.210.210"
PUBLIC_HUNDRED = "100." + "1.2.3"
PERMITTED_TEN_IP = "10." + "99.0.151"
PERMITTED_CGNAT_IP = "100." + "64.100.1"
PERMITTED_CGNAT_CONST = "100." + "100.100.100"

PINNED_FILES = {
    "companion-android/app/src/main/java/app/zippie/companion/BondStatusClient.kt": PINNED_IP,
    "companion-android/app/src/main/java/app/zippie/companion/LegAnnouncer.kt": PINNED_IP,
    "companion-android/app/src/main/java/app/zippie/companion/WifiRoute.kt": PINNED_IP,
    "companion-android/app/src/main/res/values/strings.xml": PINNED_IP,
    "companion-android/app/src/main/res/xml/network_security_config.xml": PINNED_IP,
    "companion/project.yml": PINNED_IP,
    "companion/ZippieCompanionApp/Design/BondScreen.swift": PINNED_IP,
    "companion/ZippieCompanionApp/Settings.swift": f"{PINNED_IP}\n{PINNED_HOST}",
}


def _write_files(root: Path, files: dict[str, str]) -> None:
    for rel, content in files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content + "\n", encoding="utf-8")


def _make_repo(
    tmp_path: Path,
    *,
    shipped_filler: int = 45,
    extra_tracked: int = 60,
    overrides: dict[str, str] | None = None,
) -> Path:
    script_dst = tmp_path / "scripts" / "check-no-operator-hosts.sh"
    script_dst.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(SCRIPT, script_dst)

    files = dict(PINNED_FILES)
    for i in range(shipped_filler):
        files[f"companion/Filler{i:03d}.swift"] = f"let filler{i} = {i}"
    for i in range(extra_tracked):
        files[f"docs/note_{i:03d}.txt"] = f"clean note {i}"
    if overrides:
        files.update(overrides)

    _write_files(tmp_path, files)
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    subprocess.run(["git", "add", "-A"], cwd=tmp_path, check=True)
    return script_dst


def _run_script(script: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["bash", str(script), *args],
        capture_output=True,
        text=True,
        check=False,
    )


def test_self_test_passes() -> None:
    result = _run_script(SCRIPT, "--self-test")
    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stdout.strip() == "self-test passed (6 controls: 2 must-catch, 4 must-permit)"


def test_clean_synthetic_repo_passes(tmp_path: Path) -> None:
    script = _make_repo(tmp_path)
    result = _run_script(script)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "matches the pinned allowlist (9 entries)" in result.stdout
    assert "clean - every private address is in a permitted range" in result.stdout


def test_part_one_counts_two_occurrences_on_one_line(tmp_path: Path) -> None:
    target = "companion/project.yml"
    script = _make_repo(tmp_path, overrides={target: f"{PINNED_IP} and {PINNED_IP}"})
    result = _run_script(script)
    assert result.returncode == 1
    assert f"{target}\t{PINNED_IP}\t2" in result.stdout


def test_part_one_zero_matches_emits_no_empty_filename_row(tmp_path: Path) -> None:
    """When a Part 1 pattern has zero matches, awk END emits no blank-file row."""
    target = "companion/ZippieCompanionApp/Settings.swift"
    script = _make_repo(tmp_path, overrides={target: PINNED_IP})
    result = _run_script(script)
    assert result.returncode == 1
    assert f"\t{PINNED_HOST}\t" not in result.stdout.split("--- actual ---", 1)[1]


@pytest.mark.parametrize(
    ("label", "addr"),
    [
        ("disallowed_ten", DISALLOWED_TEN),
        ("disallowed_cgnat", DISALLOWED_CGNAT),
    ],
)
def test_part_two_catches_disallowed_addresses(tmp_path: Path, label: str, addr: str) -> None:
    rel = f"docs/{label}.txt"
    script = _make_repo(tmp_path, overrides={rel: f"endpoint = https://{addr}:8080/health"})
    result = _run_script(script)
    assert result.returncode == 1
    assert f"    {rel}: {addr}" in result.stdout


def test_part_two_ignores_public_100_and_permits_allowed_ranges(tmp_path: Path) -> None:
    content = "\n".join(
        [
            f"public={PUBLIC_HUNDRED}",
            f"ten={PERMITTED_TEN_IP}",
            f"cgnat={PERMITTED_CGNAT_IP}",
            f"const={PERMITTED_CGNAT_CONST}",
        ]
    )
    script = _make_repo(tmp_path, overrides={"docs/permitted.txt": content})
    result = _run_script(script)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "clean - every private address is in a permitted range" in result.stdout


def test_part_two_refuses_scan_below_100_tracked_files(tmp_path: Path) -> None:
    script = _make_repo(tmp_path, shipped_filler=45, extra_tracked=10)
    result = _run_script(script)
    assert result.returncode == 1
    assert "this scan did not see the tree" in result.stdout


def test_part_one_refuses_scan_below_50_shipped_files(tmp_path: Path) -> None:
    script = _make_repo(tmp_path, shipped_filler=5, extra_tracked=100)
    result = _run_script(script)
    assert result.returncode == 1
    assert "this scan did not see the tree" in result.stdout


def test_this_checkout_is_clean() -> None:
    result = _run_script(SCRIPT)
    assert result.returncode == 0, result.stdout + result.stderr
