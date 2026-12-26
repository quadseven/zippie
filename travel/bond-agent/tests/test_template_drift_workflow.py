"""Tests for the shared docs check caller (.github/workflows/check.template-drift.yml).

The caller must run the canonical check from infra-public on every pull request
and on main, with the workflow and template checkout pinned to the same commit
SHA, so AGENTS.md and CLAUDE.md cannot drift from the shared block (#540).
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest


yaml = pytest.importorskip(
    "yaml",
    reason="PyYAML is required to parse GitHub Actions workflow files",
)

REPO_ROOT = Path(__file__).resolve().parents[3]
WORKFLOW_PATH = REPO_ROOT / ".github" / "workflows" / "check.template-drift.yml"
REUSABLE_PREFIX = "quadseven/infra-public/.github/workflows/_reusable.template-drift.yml@"
SHA_RE = re.compile(r"^[0-9a-f]{40}$")


def _load_workflow() -> dict:
    assert WORKFLOW_PATH.is_file(), f"Workflow file missing: {WORKFLOW_PATH}"
    return yaml.safe_load(WORKFLOW_PATH.read_text(encoding="utf-8"))


def _job() -> dict:
    data = _load_workflow()
    jobs = data.get("jobs", {})
    assert len(jobs) == 1, f"expected one thin caller job, got: {sorted(jobs)}"
    return next(iter(jobs.values()))


def test_workflow_runs_on_every_pull_request_and_on_main():
    data = _load_workflow()
    triggers = data.get("on") or data.get(True) or {}
    assert "pull_request" in triggers, "the shared docs check must run on every pull request"
    push = triggers.get("push", {})
    assert push.get("branches") == ["main"], "the shared docs check must also run on main"


def test_workflow_calls_the_pinned_reusable_check():
    uses = _job().get("uses", "")
    assert uses.startswith(REUSABLE_PREFIX), (
        f"workflow must call the infra-public template-drift reusable, got: {uses}"
    )
    sha = uses[len(REUSABLE_PREFIX) :]
    assert SHA_RE.match(sha), f"reusable workflow must be pinned to a full SHA, got: {sha}"


def test_template_checkout_uses_the_same_pinned_sha():
    job = _job()
    sha = job["uses"][len(REUSABLE_PREFIX) :]
    assert job.get("with", {}).get("script-ref") == sha, (
        "script-ref must be the same commit SHA as the workflow pin"
    )
