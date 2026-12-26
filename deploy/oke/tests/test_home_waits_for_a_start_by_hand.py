"""A merge never restarts the home end, and what waits for a start is said (#829).

Runs the workflow's own planner and its own report, with a stand-in for kubectl.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import textwrap
from pathlib import Path

import pytest

OKE = Path(__file__).resolve().parents[1]
WORKFLOW = OKE.parents[1] / ".github/workflows/deploy.oke-manifests.yml"

pytestmark = pytest.mark.skipif(shutil.which("bash") is None, reason="needs bash")


def _step(name: str) -> tuple[str, str]:
    """A step's condition and its script."""
    text = WORKFLOW.read_text(encoding="utf-8")
    body = text[text.index(f"      - name: {name}\n") + 1 :]
    body = (
        body[: body.index("\n      - name: ")] if "\n      - name: " in body else body
    )
    condition = re.search(r"^        if: (.+)$", body, re.MULTILINE)
    script = body[body.index("        run: |\n") + len("        run: |\n") :]
    return condition.group(1) if condition else "", textwrap.dedent(script)


def _git(repo: Path, *args: str) -> None:
    who = ["-c", "user.name=t", "-c", "user.email=t@example.com"]
    subprocess.run(["git", "-C", str(repo), *who, *args], check=True)


@pytest.fixture()
def checkout(tmp_path):
    """The real table and targets, with a last commit that changed home and the hub."""
    repo = tmp_path / "repo"
    shutil.copytree(
        OKE, repo / "deploy/oke", ignore=shutil.ignore_patterns("__pycache__", ".*")
    )
    _git(tmp_path, "init", "-q", str(repo))
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "before")
    for changed in ("zippie-home/zippie_home.py", "zippie-hub/kustomization.yaml"):
        with open(repo / "deploy/oke" / changed, "a", encoding="utf-8") as out:
            out.write("# changed\n")
    _git(repo, "commit", "-qam", "a merge")
    return repo


def _run(script: str, repo: Path, tmp_path: Path, **env: str):
    done = subprocess.run(
        ["bash", "-e", "-o", "pipefail", "-c", script],
        cwd=repo,
        env={
            **os.environ,
            "RUNNER_TEMP": str(tmp_path),
            "GITHUB_OUTPUT": str(tmp_path / "output"),
            "GITHUB_STEP_SUMMARY": str(tmp_path / "summary"),
            **env,
        },
        capture_output=True,
        text=True,
        check=False,
    )
    summary = tmp_path / "summary"
    return done, summary.read_text(encoding="utf-8") if summary.exists() else ""


@pytest.mark.parametrize(
    ("event", "target", "planned"),
    [
        ("push", "", ["zippie-hub"]),
        ("schedule", "", ["zippie-hub", "zippie-clienthome"]),
        ("workflow_dispatch", "zippie-home", ["zippie-home"]),
        ("workflow_dispatch", "", ["zippie-hub"]),
    ],
)
def test_only_a_start_that_names_home_applies_it(
    checkout, tmp_path, event, target, planned
):
    _, script = _step("Plan the targets")
    done, _ = _run(
        script, checkout, tmp_path, GITHUB_EVENT_NAME=event, DISPATCH_TARGET=target
    )
    assert done.returncode == 0, done.stdout + done.stderr
    plan = (tmp_path / "plan.txt").read_text(encoding="utf-8").splitlines()
    assert [line.split()[0] for line in plan] == planned
    if event == "push":
        assert "::warning::zippie-home is dispatch-only and was NOT applied" in (
            done.stdout
        )


def _report(checkout, tmp_path, diff_exit: int):
    programs = tmp_path / "bin"
    programs.mkdir()
    asked = tmp_path / "asked"
    kubectl = programs / "kubectl"
    kubectl.write_text(
        f'#!/bin/sh\necho "$*" >> "{asked}"\necho "the difference"\nexit {diff_exit}\n',
        encoding="ascii",
    )
    kubectl.chmod(0o755)
    condition, script = _step("Say what waits for a start by hand")
    done, summary = _run(
        script, checkout, tmp_path, PATH=f"{programs}:{os.environ['PATH']}"
    )
    # Reading is all it may do, and only home is started by hand.
    assert asked.read_text(encoding="ascii") == "diff -k deploy/oke/zippie-home\n"
    return condition, done, summary


def test_a_home_end_behind_main_is_said(checkout, tmp_path):
    # `kubectl diff` exits 1 when it finds a difference, and above 1 on an error.
    condition, done, summary = _report(checkout, tmp_path, 1)
    assert done.returncode == 0
    assert "::warning title=Merged, not installed::zippie-home" in done.stdout
    assert "zippie-home" in summary
    assert "github.event_name == 'schedule'" in condition


def test_a_home_end_that_matches_main_gives_no_warning(checkout, tmp_path):
    _, done, summary = _report(checkout, tmp_path, 0)
    assert (done.returncode, summary) == (0, "")
    assert "::warning" not in done.stdout


def test_a_comparison_that_fails_is_an_error_and_not_a_match(checkout, tmp_path):
    _, done, _ = _report(checkout, tmp_path, 2)
    assert done.returncode == 1
    assert "::error::" in done.stdout
