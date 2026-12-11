"""Untrusted pull requests get hosted CI; only trusted runs reach arc-zippie.

`_route.yml` is the one place that decides. Its step computes TRUSTED from the
event, and its script turns that into a runner label. Every check workflow with
a `pull_request` trigger calls it as job `route`, then each job either runs on
the routed runner (lint and tests, no secrets, read-only token) or runs only
when the route says trusted (mac mini, cluster, OIDC, secrets).

The tests evaluate the TRUSTED expression against sample events, run the route
script itself, and read every job of every routed workflow, so they pin who
gets in and where each job lands, not how a line is spelled.

Plain-text parsing on purpose: the suite runs on Python 3.9 with no PyYAML.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
from pathlib import Path
from types import SimpleNamespace as NS

import pytest

WORKFLOWS = Path(__file__).resolve().parents[3] / ".github" / "workflows"
ROUTE = WORKFLOWS / "_route.yml"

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
# The free-model lanes are not trusted: their PRs run on hosted runners.
FREE = "agent-free-models[bot]"

# Workflows that pass `signing: true` and so leave out Gemini and Datadog.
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
ROUTED = SIGNING + OTHERS

# Where every job lands for an untrusted pull request. HOSTED jobs run on
# ubuntu-latest; TRUSTED_ONLY jobs skip; PUSH_ONLY jobs never run on a PR.
HOSTED = {
    "app.companion-ios.ci.yml": set(),
    "check.android.yml": {"changes", "verdict"},
    "check.android-signing.yml": set(),
    "check.agent-tests.yml": {"changes", "pytest", "hubtest", "hubjs", "deploytest", "gotest"},
    "check.design-tokens.yml": {"drift"},
    "check.operator-hosts.yml": {"hosts"},
    "check.python-lint.yml": {"ruff"},
    "deploy.oke-manifests.yml": set(),
}
TRUSTED_ONLY = {
    "app.companion-ios.ci.yml": {"kit", "app"},
    "check.android.yml": {"unit"},
    "check.android-signing.yml": {"release-apk"},
    "check.agent-tests.yml": {"gomobile"},
    "check.design-tokens.yml": set(),
    "check.operator-hosts.yml": set(),
    "check.python-lint.yml": set(),
    "deploy.oke-manifests.yml": {"render", "deploy"},
}
PUSH_ONLY = {"deploy.oke-manifests.yml": {"cadence"}}

# Every routed job takes this exact runner: the self-hosted label only when the
# route also says trusted, so a wrong runner output still lands hosted.
ROUTED_EXPR = (
    "needs.route.outputs.trusted == 'true' && needs.route.outputs.runner || 'ubuntu-latest'"
)
ROUTED_RUNNER = re.compile(re.escape("${{ " + ROUTED_EXPR + " }}"))
TRUSTED_IF = "needs.route.outputs.trusted == 'true'"


# --- the trusted expression -------------------------------------------------


def _expression() -> str:
    text = ROUTE.read_text(encoding="utf-8")
    found = re.findall(r"\n\s+TRUSTED: \$\{\{ (.*) \}\}\n", text)
    assert len(found) == 1, f"_route.yml: expected one TRUSTED expression, found {len(found)}"
    expr = found[0].replace("&&", " and ").replace("||", " or ")
    return re.sub(r"!(?!=)", " not ", expr)


def _trusted(
    author: str,
    *,
    signing: bool = False,
    event: str = "pull_request",
    actor: str = "",
    triggering: str = "",
    head: str = REPO,
    association: str = "CONTRIBUTOR",
    ref: str = "refs/heads/main",
) -> bool:
    github = NS(
        event_name=event,
        ref=ref,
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
        "inputs": NS(signing=signing),
        "contains": lambda items, item: item in items,
        "fromJSON": json.loads,
    }
    # eval on purpose: the input is this repository's own workflow line, which
    # the same pull request could just as well change this test to bypass.
    return eval(_expression().strip(), {"__builtins__": {}}, scope) is True  # noqa: S307


def _blocks(workflow: str, author: str, **kwargs: str) -> bool:
    """True when `workflow` keeps this PR off its self-hosted jobs.

    The trusted list a workflow gets is the one its own `route` job asks for,
    so the signing flag is read from that job, not from this file.
    """
    route = _jobs(workflow)["route"]
    found = re.findall(r"uses: \./\.github/workflows/_route\.yml", route)
    assert len(found) == 1, f"{workflow}: expected one trust route, found {len(found)}"
    return not _trusted(author, signing="signing: true" in route, **kwargs)


@pytest.mark.parametrize("workflow", ROUTED)
@pytest.mark.parametrize("app", APPS)
def test_fleet_app_passes_on_its_own_pr(workflow: str, app: str) -> None:
    assert not _blocks(workflow, app)
    assert not _blocks(workflow, app, triggering=OWNER)


@pytest.mark.parametrize("workflow", ROUTED)
def test_gemini_passes_only_outside_the_signing_workflows(workflow: str) -> None:
    assert _blocks(workflow, GEMINI) == (workflow in SIGNING)


@pytest.mark.parametrize("workflow", ROUTED)
def test_datadog_passes_only_outside_the_signing_workflows(workflow: str) -> None:
    assert _blocks(workflow, DATADOG) == (workflow in SIGNING)
    # Its own PR only: never from a fork, never pushed or re-run by a stranger.
    assert _blocks(workflow, DATADOG, head="someone-else/zippie")
    assert _blocks(workflow, DATADOG, actor="someone-else", triggering=DATADOG)
    assert _blocks(workflow, DATADOG, triggering="someone-else")
    # Exact login: a look-alike App is still blocked.
    assert _blocks(workflow, "datadog-bits[bot]")


@pytest.mark.parametrize("workflow", ROUTED)
def test_unknown_author_is_blocked(workflow: str) -> None:
    assert _blocks(workflow, "someone-else")
    assert _blocks(workflow, "other-app[bot]")


@pytest.mark.parametrize("workflow", ROUTED)
def test_free_lanes_are_blocked(workflow: str) -> None:
    assert _blocks(workflow, FREE)
    assert _blocks(workflow, FREE, triggering=OWNER)


@pytest.mark.parametrize("workflow", ROUTED)
def test_app_pr_is_blocked_from_a_fork_or_an_outside_actor(workflow: str) -> None:
    app = APPS[0]
    assert _blocks(workflow, app, head="someone-else/zippie")
    assert _blocks(workflow, app, actor="someone-else", triggering=app)
    assert _blocks(workflow, app, triggering="someone-else")


@pytest.mark.parametrize("workflow", ROUTED)
def test_collaborators_and_loom_lanes_still_pass(workflow: str) -> None:
    for association in ("OWNER", "MEMBER", "COLLABORATOR"):
        assert not _blocks(workflow, "a-collaborator", association=association)
    assert not _blocks(workflow, "loom-lanes[bot]")
    # The actor allowlist covers these branches too: the collaborator's own
    # push, the owner or a listed App may push or re-run; nobody else.
    for association in ("OWNER", "MEMBER", "COLLABORATOR"):
        assert not _blocks(workflow, "a-collaborator", association=association, actor=OWNER)
        assert not _blocks(
            workflow, "a-collaborator", association=association, actor="loom-lanes[bot]"
        )
        assert not _blocks(workflow, "a-collaborator", association=association, triggering=APPS[0])
        assert _blocks(workflow, "a-collaborator", association=association, actor=FREE)
        assert _blocks(
            workflow,
            "a-collaborator",
            association=association,
            actor=FREE,
            triggering="a-collaborator",
        )
        assert _blocks(
            workflow,
            "a-collaborator",
            association=association,
            actor="a-collaborator",
            triggering=FREE,
        )
        assert _blocks(workflow, "a-collaborator", association=association, actor="someone-else")
        assert _blocks(workflow, "a-collaborator", association=association, triggering=FREE)
        assert _blocks(
            workflow, "a-collaborator", association=association, actor="other-collaborator"
        )
    assert _blocks(workflow, "a-contributor", association="CONTRIBUTOR")
    assert _blocks(workflow, "loom-lanes[bot]", actor=FREE)
    assert _blocks(workflow, "loom-lanes[bot]", triggering="someone-else")
    assert not _blocks(workflow, "loom-lanes[bot]", triggering=OWNER)


def test_a_fork_head_is_untrusted_whoever_opened_it() -> None:
    assert not _trusted("a-collaborator", association="COLLABORATOR", head="a-collaborator/zippie")
    assert not _trusted("loom-lanes[bot]", head="someone-else/zippie")


def test_only_writer_started_events_are_trusted_outside_a_pull_request() -> None:
    for event in ("push", "schedule"):
        assert _trusted("someone-else", event=event)
    # A manual dispatch counts only on main, and only from the owner or a listed App.
    for actor in (OWNER, APPS[0], "loom-lanes[bot]"):
        assert _trusted("unused", event="workflow_dispatch", actor=actor)
        assert not _trusted(
            "unused", event="workflow_dispatch", actor=actor, ref="refs/heads/topic"
        )
        assert not _trusted("unused", event="workflow_dispatch", actor=actor, ref="refs/tags/main")
    for actor in (FREE, "someone-else", "a-collaborator"):
        assert not _trusted("unused", event="workflow_dispatch", actor=actor)
    for event in ("pull_request_target", "issue_comment", "workflow_run", "merge_group"):
        assert not _trusted(APPS[0], event=event)


# --- the route script --------------------------------------------------------


def _route_script() -> str:
    text = ROUTE.read_text(encoding="utf-8")
    match = re.search(r"\n(\s+)run: \|\n((?:\1  .*\n|\s*\n)+)", text)
    assert match, "_route.yml: no run block"
    indent = len(match.group(1)) + 2
    return "".join(line[indent:] + "\n" for line in match.group(2).splitlines())


@pytest.mark.parametrize(
    "value, runner",
    [
        ("true", "arc-zippie"),
        ("false", "ubuntu-latest"),
        ("", "ubuntu-latest"),
        ("True", "ubuntu-latest"),
        ("true ", "ubuntu-latest"),
        ("1", "ubuntu-latest"),
    ],
)
def test_route_script_picks_arc_zippie_only_for_exactly_true(
    tmp_path: Path, value: str, runner: str
) -> None:
    out = tmp_path / "out"
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "TRUSTED": value,
        "GITHUB_OUTPUT": str(out),
    }
    subprocess.run(["bash", "-c", _route_script()], env=env, check=True, capture_output=True)  # noqa: S603, S607
    outputs = dict(line.split("=", 1) for line in out.read_text().splitlines())
    assert outputs == {"trusted": str(runner == "arc-zippie").lower(), "runner": runner}


def test_route_job_runs_hosted_with_no_token_and_no_checkout() -> None:
    text = ROUTE.read_text(encoding="utf-8")
    assert "runs-on: ubuntu-latest" in text
    assert "permissions: {}" in text
    assert "checkout" not in _code(text)
    assert "secrets." not in _code(text)


# --- every routed workflow ---------------------------------------------------


def _code(text: str) -> str:
    """The text without comment lines, so prose cannot satisfy or trip a check."""
    return "\n".join(line for line in text.splitlines() if not line.lstrip().startswith("#"))


def _jobs(workflow: str) -> dict[str, str]:
    text = (WORKFLOWS / workflow).read_text(encoding="utf-8")
    body = text.split("\njobs:\n", 1)[1]
    parts = re.split(r"^  ([A-Za-z0-9_-]+):\n", body, flags=re.M)
    return {parts[i]: _code(parts[i + 1]) for i in range(1, len(parts), 2)}


def _needs(job: str) -> set[str]:
    match = re.search(r"^    needs: (.*)$", job, flags=re.M)
    if not match:
        return set()
    return {n.strip() for n in match.group(1).strip("[]").split(",")}


def _if(job: str) -> str:
    match = re.search(r"^    if: (.*)$", job, flags=re.M)
    return match.group(1) if match else ""


def _runs_on(job: str) -> str:
    match = re.search(r"^    runs-on: (.*)$", job, flags=re.M) or re.search(
        r"^      runner: (.*)$", job, flags=re.M
    )
    return match.group(1).strip() if match else ""


def _workflow_permissions(workflow: str) -> str:
    text = (WORKFLOWS / workflow).read_text(encoding="utf-8")
    head = _code(text.split("\njobs:\n", 1)[0])
    match = re.search(r"^permissions:(.*?)(?=^\S|\Z)", head, flags=re.M | re.S)
    return match.group(1) if match else ""


def _job_permissions(job: str) -> str:
    match = re.search(r"^    permissions:(.*?)(?=^    \S|\Z)", job, flags=re.M | re.S)
    return match.group(1) if match else ""


def test_every_self_hosted_pull_request_workflow_is_routed() -> None:
    for path in sorted(WORKFLOWS.glob("*.yml")):
        text = _code(path.read_text(encoding="utf-8"))
        on_pr = re.search(r"^  pull_request(?:_target)?:", text, flags=re.M)
        self_hosted = "arc-zippie" in text or "self-hosted" in text
        if on_pr and self_hosted:
            assert path.name in ROUTED, f"{path.name}: self-hosted on pull_request but not routed"


@pytest.mark.parametrize("workflow", ROUTED)
def test_workflow_calls_the_route_with_the_right_list(workflow: str) -> None:
    jobs = _jobs(workflow)
    route = jobs["route"]
    assert "uses: ./.github/workflows/_route.yml" in route
    assert "permissions: {}" in route
    assert ("signing: true" in route) == (workflow in SIGNING)
    assert "guard" not in jobs, f"{workflow}: the old trust gate is still here"


@pytest.mark.parametrize("workflow", ROUTED)
def test_every_job_is_hosted_trusted_only_or_never_on_a_pr(workflow: str) -> None:
    jobs = {name: job for name, job in _jobs(workflow).items() if name != "route"}
    hosted = {n for n, j in jobs.items() if ROUTED_RUNNER.fullmatch(_runs_on(j))}
    trusted_only = {n for n, j in jobs.items() if TRUSTED_IF in _if(j)}
    push_only = {
        n for n, j in jobs.items() if _if(j).startswith("github.event_name != 'pull_request'")
    }
    assert hosted == HOSTED[workflow]
    assert trusted_only == TRUSTED_ONLY[workflow]
    assert push_only == PUSH_ONLY.get(workflow, set())
    assert hosted | trusted_only | push_only == set(jobs), f"{workflow}: a job escapes the route"
    assert not hosted & trusted_only


@pytest.mark.parametrize("workflow", ROUTED)
def test_routed_and_trusted_jobs_need_the_route(workflow: str) -> None:
    for name in HOSTED[workflow] | TRUSTED_ONLY[workflow]:
        assert "route" in _needs(_jobs(workflow)[name]), f"{workflow}: {name} does not need route"


@pytest.mark.parametrize("workflow", ROUTED)
def test_untrusted_pr_never_lands_on_arc_zippie(workflow: str) -> None:
    # The only literal self-hosted labels left belong to trusted-only or
    # push-only jobs; every other job takes the routed label.
    for name, job in _jobs(workflow).items():
        runs_on = _runs_on(job)
        if "arc-zippie" in runs_on or "self-hosted" in runs_on:
            assert name in TRUSTED_ONLY[workflow] | PUSH_ONLY.get(workflow, set()), (
                f"{workflow}: {name}"
            )


@pytest.mark.parametrize("workflow", ROUTED)
def test_hosted_jobs_see_no_secret_no_oidc_and_a_read_only_token(workflow: str) -> None:
    assert "write" not in _workflow_permissions(workflow) or not HOSTED[workflow]
    for name in HOSTED[workflow]:
        job = _jobs(workflow)[name]
        # An expression reading a secret, or a reusable call passing one on.
        assert not re.search(r"\$\{\{[^}]*\bsecrets\b", job), f"{workflow}: {name} reads a secret"
        assert not re.search(r"^\s+secrets:", job, flags=re.M), f"{workflow}: {name} passes secrets"
        assert "id-token" not in job, f"{workflow}: {name} can mint an OIDC token"
        perms = _job_permissions(job)
        assert "contents: read" in perms, f"{workflow}: {name} has no job-level contents: read"
        assert "write" not in perms, f"{workflow}: {name} has a write permission"


def test_fleet_app_prs_stay_off_the_persistent_mac_for_the_mobile_bind() -> None:
    condition = _if(_jobs("check.agent-tests.yml")["gomobile"])
    assert TRUSTED_IF in condition
    for app in APPS + [GEMINI, DATADOG]:
        assert f"github.event.pull_request.user.login != '{app}'" in condition


def test_required_checks_still_fail_closed_when_the_route_fails() -> None:
    gotest = _jobs("check.agent-tests.yml")["gotest"]
    assert "ROUTE: ${{ needs.route.result }}" in gotest
    assert '"$ROUTE" != "success"' in gotest
    verdict = _jobs("check.android.yml")["verdict"]
    assert "TRUSTED: ${{ needs.route.outputs.trusted }}" in verdict
    assert '"$TRUSTED" != "true"' in verdict


@pytest.mark.parametrize(
    "trusted, runner, expected",
    [
        ("true", "arc-zippie", "arc-zippie"),
        ("false", "ubuntu-latest", "ubuntu-latest"),
        ("false", "arc-zippie", "ubuntu-latest"),
        ("", "arc-zippie", "ubuntu-latest"),
        ("True", "arc-zippie", "ubuntu-latest"),
        ("true", "", "ubuntu-latest"),
    ],
)
def test_routed_runner_is_self_hosted_only_when_trusted(
    trusted: str, runner: str, expected: str
) -> None:
    # The job-level guard: even a wrong runner output cannot put an untrusted
    # run on arc-zippie.
    expr = ROUTED_EXPR.replace("&&", " and ").replace("||", " or ")
    scope = {"needs": NS(route=NS(outputs=NS(trusted=trusted, runner=runner)))}
    assert eval(expr, {"__builtins__": {}}, scope) == expected  # noqa: S307
