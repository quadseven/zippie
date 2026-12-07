"""Every self-hosted trust gate admits the fleet agent Apps on their own PRs only.

Each gate is one step whose `if:` is true when the pull request must be
blocked. The tests evaluate that expression against sample events, so they pin
who gets in and not how the line is spelled.

Plain-text parsing on purpose: the suite runs on Python 3.9 with no PyYAML.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from types import SimpleNamespace as NS

import pytest

WORKFLOWS = Path(__file__).resolve().parents[3] / ".github" / "workflows"

REPO = "quadseven/zippie"
OWNER = "quadseven"
APPS = [
    "agent-anthropic-claude-code[bot]",
    "agent-meta-muse[bot]",
    "agent-openai-dot[bot]",
    "agent-openai-codex[bot]",
]
GEMINI = "agent-google-gemini[bot]"
# Datadog Bits Code opens PRs as the Datadog App (operator decision
# 2026-12-07): admitted like Gemini, outside the signing workflows only,
# and kept off the persistent mac mini.
DATADOG = "datadog[bot]"

# The signing workflows do not admit the Gemini App.
SIGNING = [
    "app.companion-ios.ci.yml",
    "check.android.yml",
    "check.android-signing.yml",
]
OTHERS = [
    "check.agent-tests.yml",
    "check.design-tokens.yml",
    "check.operator-hosts.yml",
    "check.python-lint.yml",
    "deploy.oke-manifests.yml",
]
GATES = SIGNING + OTHERS


def _blocks(
    workflow: str,
    author: str,
    *,
    actor: str = "",
    triggering: str = "",
    head: str = REPO,
    association: str = "CONTRIBUTOR",
) -> bool:
    text = (WORKFLOWS / workflow).read_text(encoding="utf-8")
    found = re.findall(r'- name: "Block untrusted[^\n]*\n\s+if: \$\{\{ (.*) \}\}\n', text)
    assert len(found) == 1, f"{workflow}: expected one trust gate, found {len(found)}"
    expr = found[0].replace("&&", " and ").replace("||", " or ")
    expr = re.sub(r"!(?!=)", " not ", expr)
    github = NS(
        event_name="pull_request",
        repository=REPO,
        repository_owner=OWNER,
        actor=actor or author,
        triggering_actor=triggering or actor or author,
        event=NS(
            pull_request=NS(
                author_association=association,
                user=NS(login=author),
                head=NS(repo=NS(full_name=head)),
            )
        ),
    )
    scope = {
        "github": github,
        "contains": lambda items, item: item in items,
        "fromJSON": json.loads,
    }
    # eval on purpose: the input is this repository's own workflow line, which
    # the same pull request could just as well change this test to bypass.
    return bool(eval(expr.strip(), {"__builtins__": {}}, scope))  # noqa: S307


@pytest.mark.parametrize("workflow", GATES)
@pytest.mark.parametrize("app", APPS)
def test_fleet_app_passes_on_its_own_pr(workflow: str, app: str) -> None:
    assert not _blocks(workflow, app)
    assert not _blocks(workflow, app, triggering=OWNER)


@pytest.mark.parametrize("workflow", GATES)
def test_gemini_passes_only_outside_the_signing_workflows(workflow: str) -> None:
    assert _blocks(workflow, GEMINI) == (workflow in SIGNING)


@pytest.mark.parametrize("workflow", GATES)
def test_datadog_passes_only_outside_the_signing_workflows(workflow: str) -> None:
    assert _blocks(workflow, DATADOG) == (workflow in SIGNING)
    # Its own PR only: never from a fork, never pushed or re-run by a stranger.
    assert _blocks(workflow, DATADOG, head="someone-else/zippie")
    assert _blocks(workflow, DATADOG, actor="someone-else", triggering=DATADOG)
    assert _blocks(workflow, DATADOG, triggering="someone-else")
    # Exact login: a look-alike App is still blocked.
    assert _blocks(workflow, "datadog-bits[bot]")


@pytest.mark.parametrize("workflow", GATES)
def test_unknown_author_is_blocked(workflow: str) -> None:
    assert _blocks(workflow, "someone-else")
    assert _blocks(workflow, "other-app[bot]")


@pytest.mark.parametrize("workflow", GATES)
def test_app_pr_is_blocked_from_a_fork_or_an_outside_actor(workflow: str) -> None:
    app = APPS[0]
    assert _blocks(workflow, app, head="someone-else/zippie")
    assert _blocks(workflow, app, actor="someone-else", triggering=app)
    assert _blocks(workflow, app, triggering="someone-else")


@pytest.mark.parametrize("workflow", GATES)
def test_collaborators_and_loom_lanes_still_pass(workflow: str) -> None:
    assert not _blocks(workflow, "a-collaborator", association="COLLABORATOR")
    assert not _blocks(workflow, "loom-lanes[bot]")


def test_fleet_app_prs_stay_off_the_persistent_mac_for_the_mobile_bind() -> None:
    text = (WORKFLOWS / "check.agent-tests.yml").read_text(encoding="utf-8")
    job = text.split("\n  gomobile:\n", 1)[1]
    condition = re.search(r"\n    if: (.*)\n", job).group(1)
    for app in APPS + [GEMINI, DATADOG]:
        assert f"github.event.pull_request.user.login != '{app}'" in condition
