"""The companion trees must not name a Datadog intake again (#405)."""

from __future__ import annotations

import re
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
SCRIPT = ROOT / "scripts" / "check-no-datadog-intake.sh"
WORKFLOW = ROOT / ".github" / "workflows" / "check.operator-hosts.yml"

# Spelled in two halves so this file never matches the pattern it plants.
VENDOR = "datadog" + "hq"
INTAKE = "http-intake" + ".logs"


def _repo(tmp_path: Path, files: dict) -> Path:
    for name, text in files.items():
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    subprocess.run(["git", "add", "-A"], cwd=tmp_path, check=True)
    return tmp_path


def _run(root: Path) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["bash", str(SCRIPT), str(root)], capture_output=True, text=True, check=False
    )


CLEAN = {"companion/App.swift": "let a = 1\n", "companion-android/App.kt": "val a = 1\n"}


def test_clean_trees_pass(tmp_path: Path) -> None:
    result = _run(_repo(tmp_path, CLEAN))
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.parametrize("tree", ["companion", "companion-android"])
@pytest.mark.parametrize("needle", [VENDOR + ".com", INTAKE, VENDOR.upper()])
def test_a_reference_in_either_tree_fails(tmp_path: Path, tree: str, needle: str) -> None:
    files = dict(CLEAN, **{f"{tree}/Bad.txt": f"https://example.{needle}\n"})
    result = _run(_repo(tmp_path, files))
    assert result.returncode == 1
    assert f"{tree}/Bad.txt" in result.stdout


def test_a_missing_tree_fails_instead_of_scanning_nothing(tmp_path: Path) -> None:
    result = _run(_repo(tmp_path, {"companion/App.swift": "let a = 1\n"}))
    assert result.returncode == 1
    assert "nothing was scanned" in result.stdout


def test_this_checkout_is_clean() -> None:
    result = _run(ROOT)
    assert result.returncode == 0, result.stdout + result.stderr


def test_the_unfiltered_pull_request_workflow_runs_it() -> None:
    text = WORKFLOW.read_text(encoding="utf-8")
    assert re.search(r"run: bash scripts/check-no-datadog-intake\.sh\n", text)
