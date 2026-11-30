"""Workflow hygiene for the two workflows the quarantine report flagged (#338).

Every third-party action must be pinned to a 40-hex commit SHA (a tag can be
moved under us), and every job must carry `timeout-minutes:` so a hung step
cannot hold a self-hosted runner for the 6-hour default. The router deploy's
path filter must also skip merges that touch nothing the router runs (#394).

Plain-text parsing on purpose: this suite runs on Python 3.9 with no PyYAML,
and a test that skips when YAML is missing would prove nothing in CI.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]
WORKFLOWS = REPO_ROOT / ".github" / "workflows"

CHECKED = ["check.device-drift.yml", "deploy.travel-router.yml"]

USES_RE = re.compile(r"^\s*(?:-\s+)?uses:\s*['\"]?([^'\"\s#]+)", re.MULTILINE)
SHA_RE = re.compile(r"@[0-9a-f]{40}$")


def _jobs(text: str) -> dict:
    """Map job id -> job body text, for the top-level `jobs:` block."""
    lines = text.splitlines()
    try:
        start = next(i for i, ln in enumerate(lines) if ln.rstrip() == "jobs:")
    except StopIteration:
        return {}
    jobs: dict = {}
    current = None
    for ln in lines[start + 1 :]:
        if ln and not ln[0].isspace() and not ln.startswith("#"):
            break
        m = re.match(r"^  ([A-Za-z0-9_-]+):\s*$", ln)
        if m:
            current = m.group(1)
            jobs[current] = []
        elif current is not None:
            jobs[current].append(ln)
    return {k: "\n".join(v) for k, v in jobs.items()}


@pytest.mark.parametrize("name", CHECKED)
def test_every_action_is_sha_pinned(name):
    text = (WORKFLOWS / name).read_text(encoding="utf-8")
    refs = [u for u in USES_RE.findall(text) if not u.startswith("./")]
    assert refs, f"{name}: expected at least one action reference"
    unpinned = [u for u in refs if not SHA_RE.search(u)]
    assert not unpinned, f"{name}: actions not pinned to a 40-hex SHA: {unpinned}"


@pytest.mark.parametrize("name", CHECKED)
def test_every_job_has_timeout(name):
    jobs = _jobs((WORKFLOWS / name).read_text(encoding="utf-8"))
    assert jobs, f"{name}: no jobs found"
    missing = [
        job
        for job, body in jobs.items()
        if not re.search(r"^    timeout-minutes:\s*\d+", body, re.MULTILINE)
    ]
    assert not missing, f"{name}: jobs without timeout-minutes: {missing}"


PATH_ITEM_RE = re.compile(r"^\s+-\s+'([^']+)'\s*$")


def _push_paths(text: str) -> list:
    """The `on.push.paths` patterns, in order (comments skipped)."""
    lines = text.splitlines()
    start = next(i for i, ln in enumerate(lines) if ln.strip() == "paths:")
    indent = len(lines[start]) - len(lines[start].lstrip())
    patterns = []
    for ln in lines[start + 1 :]:
        if not ln.strip() or ln.lstrip().startswith("#"):
            continue
        if len(ln) - len(ln.lstrip()) <= indent:
            break
        m = PATH_ITEM_RE.match(ln)
        assert m, f"unparsed paths entry: {ln!r}"
        patterns.append(m.group(1))
    return patterns


def _glob_re(pattern: str):
    """GitHub path glob: `**` crosses directories, `*` does not."""
    out = ""
    i = 0
    while i < len(pattern):
        if pattern.startswith("**", i):
            out += ".*"
            i += 2
        elif pattern[i] == "*":
            out += "[^/]*"
            i += 1
        else:
            out += re.escape(pattern[i])
            i += 1
    return re.compile(out + r"\Z")


def _triggers(patterns: list, changed: list) -> bool:
    """GitHub semantics: the last matching pattern decides each file."""
    for path in changed:
        included = False
        for pat in patterns:
            negated = pat.startswith("!")
            if _glob_re(pat.lstrip("!")).match(path):
                included = not negated
        if included:
            return True
    return False


DEPLOY_PATHS = _push_paths((WORKFLOWS / "deploy.travel-router.yml").read_text(encoding="utf-8"))


def test_a_go_only_merge_does_not_deploy_the_router():
    # #394: the router runs the Python datapath (D38); a Go-only merge must
    # not restart the live bond.
    changed = [
        "travel/datapath-go/zippie/retransmit.go",
        "travel/datapath-go/zippie/nack_leg_progress_test.go",
        "travel/datapath-go/go.mod",
    ]
    assert not _triggers(DEPLOY_PATHS, changed)


@pytest.mark.parametrize(
    "path",
    [
        "travel/bond-agent/zippie/agent.py",
        "travel/gl-mt3000/lan-guard.sh",
        "scripts/deploy-openwrt.sh",
    ],
)
def test_a_merge_touching_shipped_files_still_deploys(path):
    assert _triggers(DEPLOY_PATHS, ["travel/datapath-go/go.mod", path])


def test_the_deploy_script_ships_nothing_from_the_go_tree():
    # The exclusion above is only safe while the router consumes nothing
    # from travel/datapath-go.
    script = (REPO_ROOT / "scripts" / "deploy-openwrt.sh").read_text(encoding="utf-8")
    assert "datapath-go" not in script
