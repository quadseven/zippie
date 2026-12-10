"""check.android.yml reports `android verdict` on every pull request.

The workflow runs on every PR so its verdict can be a required check, while the
mac mini stays reserved for PRs that touch the app. These tests pin the three
parts that make that safe: no PR path filter, a classifier that matches exactly
the push filter, and a verdict that passes only on a real pass or a logged skip.

Plain-text parsing on purpose: the suite runs on Python 3.9 with no PyYAML.
"""

from __future__ import annotations

import os
import re
import subprocess
import textwrap
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
WORKFLOW = ROOT / ".github" / "workflows" / "check.android.yml"


def _text() -> str:
    return WORKFLOW.read_text(encoding="utf-8")


def _job(name: str) -> str:
    """The block of one top-level job, from its id line to the next job."""
    lines = _text().splitlines()
    start = lines.index(f"  {name}:")
    end = next(
        (i for i in range(start + 1, len(lines)) if re.match(r"^  [A-Za-z0-9_-]+:\s*$", lines[i])),
        len(lines),
    )
    return "\n".join(lines[start:end])


def _android_re() -> str:
    match = re.search(r"ANDROID_RE: '([^']+)'", _text())
    assert match
    return match.group(1)


def _verdict_script() -> str:
    job = _job("verdict")
    body = job.split("        run: |\n", 1)[1]
    return textwrap.dedent(body)


def test_pull_request_has_no_path_filter():
    text = _text()
    on = text[text.index("\non:") : text.index("\npermissions:")]
    pr = on[on.index("  pull_request:") :]
    assert pr.splitlines()[1].strip() == "workflow_dispatch: {}"
    # The push filter on main stays.
    push = on[on.index("  push:") : on.index("  pull_request:")]
    assert "- 'companion-android/**'" in push
    assert "- '.github/workflows/check.android.yml'" in push


@pytest.mark.parametrize(
    "path, android",
    [
        ("companion-android/app/build.gradle.kts", True),
        ("companion-android/README.md", True),
        (".github/workflows/check.android.yml", True),
        ("companion/ZippieCompanionKit/Package.swift", False),
        ("companion-androidx/file", False),
        (".github/workflows/check.android-signing.yml", False),
        (".github/workflows/check.android.yml.bak", False),
        ("travel/datapath-go/go.mod", False),
        ("docs/companion-android/notes.md", False),
    ],
)
def test_classifier_matches_exactly_the_push_filter(path, android):
    assert bool(re.search(_android_re(), path)) is android


def test_classifier_matches_the_lane_contract():
    contract = (ROOT / ".loom" / "validation.conf").read_text(encoding="ascii")
    assert f"grep -qE '{_android_re()}'" in contract


def test_mac_mini_is_gated_on_the_classifier_and_the_trust_route():
    gate = "if: ${{ needs.route.outputs.trusted == 'true' && needs.changes.outputs.android == 'true' }}"
    unit = _job("unit")
    assert "needs: [route, changes]" in unit and gate in unit
    assert "mac-mini" in unit
    # The classifier never checks out or runs PR code, and runs on the routed
    # runner, so an untrusted PR never reaches arc-zippie for it.
    changes = _job("changes")
    assert "actions/checkout" not in changes
    assert (
        "runs-on: ${{ needs.route.outputs.trusted == 'true' && needs.route.outputs.runner || 'ubuntu-latest' }}"
        in changes
    )
    assert "needs: route" in changes


def test_verdict_always_runs_on_linux_under_its_exact_name():
    verdict = _job("verdict")
    assert "    name: android verdict\n" in verdict
    assert "if: ${{ always() }}" in verdict
    assert "needs: [route, changes, unit]" in verdict
    assert (
        "runs-on: ${{ needs.route.outputs.trusted == 'true' && needs.route.outputs.runner || 'ubuntu-latest' }}"
        in verdict
    )


@pytest.mark.parametrize(
    "changes, android, trusted, unit, passes",
    [
        # Unrelated PR: logged skip, whoever opened it.
        ("success", "false", "true", "skipped", True),
        ("success", "false", "false", "skipped", True),
        # Android PR from a trusted author with green tests.
        ("success", "true", "true", "success", True),
        # Untrusted author touching android: unit is skipped, verdict fails.
        ("success", "true", "false", "skipped", False),
        ("success", "true", "false", "success", False),
        ("success", "true", "", "skipped", False),
        ("success", "true", "true", "failure", False),
        ("success", "true", "true", "cancelled", False),
        ("success", "true", "true", "skipped", False),
        # Classifier could not compute the diff: fail closed.
        ("failure", "", "true", "skipped", False),
        ("cancelled", "", "true", "skipped", False),
        ("success", "", "true", "skipped", False),
        ("success", "maybe", "true", "success", False),
    ],
)
def test_verdict_passes_only_on_a_real_pass_or_a_logged_skip(
    changes, android, trusted, unit, passes
):
    result = subprocess.run(
        ["/bin/bash", "-c", _verdict_script()],
        env={
            **os.environ,
            "CHANGES": changes,
            "ANDROID": android,
            "TRUSTED": trusted,
            "UNIT": unit,
        },
        capture_output=True,
        text=True,
        check=False,
    )
    assert (result.returncode == 0) is passes, result.stdout + result.stderr
    if passes and android == "false":
        assert "android verdict SKIPPED" in result.stdout


def _classify(tmp_path, files, changed_files=None):
    """Run the `changes` job's script against a local stub of the files API."""
    import json
    import threading
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    class Stub(BaseHTTPRequestHandler):
        def do_GET(self):
            page = int(self.path.rsplit("page=", 1)[1])
            body = json.dumps(files[(page - 1) * 100 : page * 100]).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Stub)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    out = tmp_path / "github_output"
    out.write_text("")
    script = textwrap.dedent(_job("changes").split("        run: |\n", 1)[1])
    try:
        result = subprocess.run(
            ["/bin/bash", "-c", script],
            env={
                **os.environ,
                "EVENT": "pull_request",
                "API_URL": f"http://127.0.0.1:{server.server_address[1]}",
                "REPO": "owner/repo",
                "PR_NUMBER": "1",
                "CHANGED_FILES": str(len(files) if changed_files is None else changed_files),
                "GH_TOKEN": "unused",
                "ANDROID_RE": _android_re(),
                "GITHUB_OUTPUT": str(out),
            },
            capture_output=True,
            text=True,
            check=False,
        )
    finally:
        server.shutdown()
    return result, out.read_text()


def test_classifier_counts_a_rename_out_of_the_app(tmp_path):
    files = [{"filename": "docs/old-app.kt", "previous_filename": "companion-android/app.kt"}]
    result, output = _classify(tmp_path, files)
    assert result.returncode == 0, result.stdout + result.stderr
    assert output == "android=true\n"


def test_classifier_skips_an_unrelated_pr_across_pages(tmp_path):
    files = [{"filename": f"docs/{i}.md"} for i in range(150)]
    result, output = _classify(tmp_path, files)
    assert result.returncode == 0, result.stdout + result.stderr
    assert output == "android=false\n"


def test_classifier_fails_closed_on_a_short_listing(tmp_path):
    result, output = _classify(tmp_path, [{"filename": "docs/a.md"}], changed_files=3001)
    assert result.returncode != 0
    assert "failing closed" in result.stdout + result.stderr
    assert output == ""


def test_classifier_listing_cannot_issue_workflow_commands(tmp_path):
    files = [{"filename": "::error::injected"}]
    result, _ = _classify(tmp_path, files)
    lines = result.stdout.splitlines()
    start = next(i for i, ln in enumerate(lines) if ln.startswith("::stop-commands::"))
    token = lines[start].split("::stop-commands::", 1)[1]
    end = lines.index(f"::{token}::")
    assert start < lines.index("  ::error::injected") < end
    assert len(token) >= 32
