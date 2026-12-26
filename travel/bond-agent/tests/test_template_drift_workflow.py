"""Tests for the shared docs check caller (.github/workflows/check.template-drift.yml).

The caller must run the canonical check from infra-public on every pull request
and on main, with the workflow and template checkout pinned to the same commit
SHA, so AGENTS.md and CLAUDE.md cannot drift from the shared block (#540).
"""

from __future__ import annotations

import re
from pathlib import Path

import yaml

REPO_ROOT = Path(__file__).resolve().parents[3]
WORKFLOW_PATH = REPO_ROOT / ".github" / "workflows" / "check.template-drift.yml"
REUSABLE_PREFIX = "quadseven/infra-public/.github/workflows/_reusable.template-drift.yml@"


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
    assert not triggers["pull_request"], (
        "a filter on pull_request would leave some pull requests unchecked"
    )
    push = triggers.get("push", {})
    assert push.get("branches") == ["main"], "the shared docs check must also run on main"


def test_the_workflow_and_its_templates_come_from_the_same_full_commit():
    job = _job()
    uses = job.get("uses", "")
    assert uses.startswith(REUSABLE_PREFIX), f"must call the shared docs check, got: {uses}"
    pin = uses.removeprefix(REUSABLE_PREFIX)
    assert re.fullmatch(r"[0-9a-f]{40}", pin), f"must pin a full commit SHA, got: {pin}"
    assert job.get("with", {}).get("script-ref") == pin, (
        "script-ref must be the same commit as the workflow pin"
    )
