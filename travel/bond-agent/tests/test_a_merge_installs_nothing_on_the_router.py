"""Only a person's start installs on the travel router, and what waits is visible (#824)."""

from __future__ import annotations

import importlib.util
import io
import json
import os
import re
import subprocess
import textwrap
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

import pytest

ROOT = Path(__file__).resolve().parents[3]
DEPLOY = ROOT / ".github/workflows/deploy.travel-router.yml"
DRIFT = ROOT / ".github/workflows/check.device-drift.yml"
CHECKER = ROOT / "scripts/check-device-drift.py"


def _block(text: str, head: str) -> str:
    """The lines under a top-level key, without comments."""
    lines = text.splitlines()
    start = lines.index(head) + 1
    end = next((i for i in range(start, len(lines)) if re.match(r"[a-z]", lines[i])), len(lines))
    return "\n".join(ln for ln in lines[start:end] if not ln.lstrip().startswith("#"))


def _step(text: str, name: str) -> str:
    """The shell script of one step."""
    body = text[text.index(f"- name: {name}\n") :]
    script = body[body.index("run: |\n") + len("run: |\n") :]
    end = re.search(r"^      (?:- |#)", script, re.MULTILINE)
    return textwrap.dedent(script[: end.start()] if end else script)


def test_the_router_install_has_no_trigger_but_a_start_by_hand():
    triggers = _block(DEPLOY.read_text(encoding="utf-8"), "on:")
    assert re.findall(r"^  (\w+):", triggers, re.MULTILINE) == ["workflow_dispatch"]
    commit = triggers[triggers.index("      commit:") : triggers.index("      reinstall:")]
    assert "required: true" in commit
    assert "default:" not in commit
    assert "default: false" in triggers[triggers.index("      reinstall:") :]


@pytest.mark.parametrize("reinstall", ["false", "true"])
@pytest.mark.parametrize("said", ["== nothing to install", "== arming the rollback"])
def test_a_run_that_installed_nothing_says_so_and_can_be_made_to_install(tmp_path, reinstall, said):
    (tmp_path / "scripts").mkdir()
    script = tmp_path / "scripts/deploy-openwrt.sh"
    script.write_text(f'#!/bin/sh\necho "asked: $*"\necho "{said}"\n')
    script.chmod(0o755)
    done = subprocess.run(
        [
            "bash",
            "-c",
            _step(DEPLOY.read_text(encoding="utf-8"), "Deploy, and let the script prove it"),
        ],
        cwd=tmp_path,
        env={
            **os.environ,
            "ROUTER_HOST": "router",
            "REINSTALL": reinstall,
            "RUNNER_TEMP": str(tmp_path),
        },
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert done.returncode == 0, done.stderr
    assert ("asked: router --reinstall" in done.stdout) == (reinstall == "true")
    assert ("::notice::NOTHING WAS INSTALLED" in done.stdout) == ("nothing" in said)


def test_a_failed_install_fails_the_run(tmp_path):
    (tmp_path / "scripts").mkdir()
    script = tmp_path / "scripts/deploy-openwrt.sh"
    script.write_text("#!/bin/sh\nexit 1\n")
    script.chmod(0o755)
    step = _step(DEPLOY.read_text(encoding="utf-8"), "Deploy, and let the script prove it")
    env = {**os.environ, "ROUTER_HOST": "r", "REINSTALL": "false", "RUNNER_TEMP": str(tmp_path)}
    assert subprocess.run(["bash", "-c", step], cwd=tmp_path, env=env, timeout=30).returncode == 1


def test_no_other_workflow_runs_the_router_install():
    runs = [
        path.name
        for path in (ROOT / ".github/workflows").glob("*.yml")
        for line in path.read_text(encoding="utf-8").splitlines()
        if "scripts/deploy-openwrt.sh" in line
        and not line.lstrip().startswith(("#", "- 'scripts/deploy-openwrt.sh'"))
    ]
    assert runs == ["deploy.travel-router.yml"]


def _git(repo: Path, *args: str) -> str:
    who = ["-c", "user.name=t", "-c", "user.email=t@example.com"]
    done = subprocess.run(
        ["git", "-C", str(repo), *who, *args], check=True, capture_output=True, text=True
    )
    return done.stdout.strip()


@pytest.fixture()
def history(tmp_path):
    """A main with three merges, the last one for the engine only, and a side branch."""
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    commits = {}
    for name, path in (
        ("installed", "travel/bond-agent/zippie/a.py"),
        ("docs", "travel/README.md"),
        ("engine", "travel/datapath-go/b.go"),
    ):
        (repo / path).parent.mkdir(parents=True, exist_ok=True)
        (repo / path).write_text(name, encoding="utf-8")
        _git(repo, "add", "-A")
        _git(repo, "commit", "-qm", f"The {name} change")
        commits[name] = _git(repo, "rev-parse", "HEAD")
    _git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
    _git(repo, "checkout", "-qb", "side")
    _git(repo, "commit", "-qm", "Not merged", "--allow-empty")
    commits["side"] = _git(repo, "rev-parse", "HEAD")
    _git(repo, "checkout", "-q", "main")
    return repo, commits


def _choose(repo: Path, commit: str) -> subprocess.CompletedProcess:
    script = _step(DEPLOY.read_text(encoding="utf-8"), "Take the named commit")
    return subprocess.run(
        ["bash", "-c", script],
        cwd=repo,
        env={**os.environ, "COMMIT": commit},
        capture_output=True,
        text=True,
    )


def test_the_install_takes_exactly_the_named_commit(history):
    repo, commits = history
    assert _choose(repo, commits["installed"]).returncode == 0
    assert _git(repo, "rev-parse", "HEAD") == commits["installed"]


@pytest.mark.parametrize("case", ["empty", "short", "branch", "command", "side", "unknown"])
def test_the_install_refuses_anything_but_a_full_commit_of_main(history, case, tmp_path):
    repo, commits = history
    ran = tmp_path / "ran"
    named = {
        "empty": "",
        "short": commits["engine"][:12],
        "branch": "main",
        "command": f"$(touch {ran})",
        "side": commits["side"],
        "unknown": "0" * 40,
    }[case]
    done = _choose(repo, named)
    assert done.returncode != 0
    assert "::error::" in done.stdout
    assert _git(repo, "rev-parse", "HEAD") == commits["engine"], "it moved to another commit"
    assert not ran.exists()


def _release(repo: Path, text: str, branch: str = "main") -> None:
    """Name a release on a branch; only what lies on main counts."""
    _git(repo, "checkout", "-q", branch)
    (repo / "travel").mkdir(exist_ok=True)
    (repo / "travel/router-release.txt").write_text(text, encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "Name a release")
    if branch == "main":
        _git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
    _git(repo, "checkout", "-q", "main")


def test_the_install_takes_the_one_release_that_main_names(history):
    repo, commits = history
    _release(repo, f"# why\n\n{commits['side']}\n")
    done = _choose(repo, commits["side"])
    assert done.returncode == 0, done.stdout
    assert "main names it" in done.stdout
    assert _git(repo, "rev-parse", "HEAD") == commits["side"]
    _git(repo, "checkout", "-q", "main")
    assert _choose(repo, commits["installed"]).returncode == 0, "a commit of main still goes"


@pytest.mark.parametrize("case", ["two names", "another", "comment", "own branch", "unknown"])
def test_no_other_commit_beside_main_is_a_release(history, case):
    repo, commits = history
    side = commits["side"]
    if case == "own branch":
        _release(repo, f"{side}\n", branch="side")
    else:
        text = {
            "two names": f"{side}\n{commits['engine']}\n",
            "another": f"{commits['engine']}\n",
            "comment": f"# {side}\n",
            "unknown": "1" * 40 + "\n",
        }[case]
        _release(repo, text)
    before = _git(repo, "rev-parse", "HEAD")
    done = _choose(repo, "1" * 40 if case == "unknown" else side)
    assert done.returncode != 0
    assert "::error::" in done.stdout
    assert _git(repo, "rev-parse", "HEAD") == before


def _reach(tmp_path, ssh_script: str, host: str = "router.example.com"):
    programs = tmp_path / "bin"
    programs.mkdir()
    ssh = programs / "ssh"
    ssh.write_text(f"#!/bin/sh\n{ssh_script}\n", encoding="utf-8")
    ssh.chmod(0o755)
    return subprocess.run(
        ["bash", "-c", _step(DEPLOY.read_text(encoding="utf-8"), "Is the router even there?")],
        env={**os.environ, "PATH": f"{programs}:{os.environ['PATH']}", "ROUTER_HOST": host},
        capture_output=True,
        text=True,
    )


# ssh's own messages, from its manual and source, with documentation addresses.
@pytest.mark.parametrize(
    ("said", "code", "why"),
    [
        (
            "ssh: connect to host router.example.com port 22: Connection timed out",
            255,
            "ssh ended with 255: ssh: connect to host [router] port 22: Connection timed out",
        ),
        (
            "root@192.0.2.7: Permission denied (publickey).",
            255,
            "ssh ended with 255: root@[address]: Permission denied (publickey).",
        ),
        (
            "Connection closed by 2001:db8::7 port 22",
            255,
            "ssh ended with 255: Connection closed by [address] port 22",
        ),
        (
            "The fingerprint sent by the remote host is\nSHA256:abc/DEF+123.\nHost key verification failed.",
            255,
            "remote host is [key] Host key verification failed.",
        ),
        ("", 124, "ssh ended with 124: no answer within 20 seconds"),
        ("", 1, "ssh ended with 1: no message"),
    ],
)
def test_an_install_that_finds_no_router_fails_and_says_why(tmp_path, said, code, why):
    done = _reach(tmp_path, f"cat >&2 <<'E'\n{said}\nE\nexit {code}" if said else f"exit {code}")
    assert done.returncode == 1
    assert "nothing was installed" in done.stdout
    assert why in done.stdout
    # One annotation on one line: what a router says cannot start another command.
    assert done.stdout.count("\n") == 1
    for private in ("router.example.com", "192.0.2.7", "2001:db8", "abc/DEF"):
        assert private not in done.stdout + done.stderr


def test_a_router_that_answers_goes_on_and_is_not_named(tmp_path):
    done = _reach(tmp_path, "echo 'Warning: Permanently added 192.0.2.7' >&2; exit 0")
    assert (done.returncode, done.stderr) == (0, "")
    assert done.stdout == "::notice::the router answered\n"


def _check(monkeypatch, tmp_path, repo: Path, commit, *args: str) -> tuple[int, str, str]:
    """Run the drift check against a router that says it runs `commit`."""
    spec = importlib.util.spec_from_file_location("device_drift", CHECKER)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    monkeypatch.setattr(module, "REPO", repo)
    monkeypatch.setattr(module, "expected_values", lambda _repo: ("c0de", "c0f1"))
    summary = tmp_path / "summary"
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
    status = {
        "build": {
            "fingerprint": "c0de" if "same" in args else "01d",
            "commit": None if isinstance(commit, OSError) else commit,
        },
        "config_repo_sha256": "c0f1",
    }
    flags = [arg for arg in args if arg.startswith("--")]
    out = io.StringIO()
    answer = commit if isinstance(commit, OSError) else io.BytesIO(json.dumps(status).encode())
    with patch.object(module, "urlopen", side_effect=[answer]), redirect_stdout(out):
        code = module.main([*flags, "http://router.example.com/api/status"])
    return code, out.getvalue(), summary.read_text(encoding="utf-8") if summary.exists() else ""


@pytest.mark.parametrize("fingerprint", ["same", "different"])
def test_a_merge_says_what_waits_even_when_only_the_engine_changed(
    monkeypatch, tmp_path, history, fingerprint
):
    # The fingerprint covers the Python package only, so an engine change reads as a match.
    repo, commits = history
    code, out, summary = _check(
        monkeypatch, tmp_path, repo, commits["installed"][:7], "--waiting", fingerprint
    )
    assert code == 0
    assert "::warning title=Merged, not installed::" in out
    assert "The engine change" in summary
    assert "The docs change" not in summary, "a README never reaches the router"
    assert "The installed change" not in summary


def test_the_daily_check_still_fails_on_drift(monkeypatch, tmp_path, history):
    repo, commits = history
    code, out, _ = _check(monkeypatch, tmp_path, repo, commits["installed"][:7])
    assert code == 2
    assert "::warning title=Merged, not installed::" in out


def test_a_router_that_has_everything_gives_no_warning(monkeypatch, tmp_path, history):
    repo, commits = history
    code, out, summary = _check(
        monkeypatch, tmp_path, repo, commits["engine"][:7], "--waiting", "same"
    )
    assert (code, summary) == (0, "")
    assert "::warning" not in out


@pytest.mark.parametrize("commit", [None, "unknown", "main", "--all", "abcdef1", 7])
def test_a_commit_that_main_does_not_hold_is_said_and_never_run(
    monkeypatch, tmp_path, history, commit
):
    code, out, _ = _check(monkeypatch, tmp_path, history[0], commit, "--waiting")
    assert code == 0
    assert "::warning title=Merged, not installed::" in out
    assert "cannot say what waits" in out


def test_a_router_that_does_not_answer_is_visible_after_a_merge(monkeypatch, tmp_path, history):
    code, out, _ = _check(monkeypatch, tmp_path, history[0], OSError("no route"), "--waiting")
    assert code == 0
    assert "::warning title=Device not reached::" in out


def test_every_merge_that_could_wait_starts_the_check():
    triggers = _block(DRIFT.read_text(encoding="utf-8"), "on:")
    paths = re.findall(r"^      - '(.+)'$", triggers, re.MULTILINE)
    spec = importlib.util.spec_from_file_location("device_drift", CHECKER)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    # git writes an excluded path as :(exclude), the workflow as !.
    as_git = [f":(glob,exclude){p[1:]}" if p.startswith("!") else f":(glob){p}" for p in paths]
    assert as_git == module.ROUTER_PATHS
    assert "fetch-depth: 0" in DRIFT.read_text(encoding="utf-8")
