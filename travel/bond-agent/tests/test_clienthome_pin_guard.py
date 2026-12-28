"""The clienthome build says when the manifest pins another image; it does not fail for it.

An install of the home end is a step a person takes, and the manifest names the image
they installed. It may stand behind main on purpose. The step is read out of the
workflow and run as it is.
"""

import subprocess
import textwrap
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[3]
WORKFLOW = REPO / ".github/workflows/build.clienthome-image.yml"
STEP = "- name: Guard - the manifest pins the digest this commit publishes"
IMAGE = "registry.example/clienthome"
PINNED, NEWER = "sha256:" + "a" * 64, "sha256:" + "b" * 64


def _script():
    lines = (
        WORKFLOW.read_text(encoding="utf-8")
        .split(STEP)[1]
        .split("        run: |\n")[1]
        .splitlines()
    )
    end = next(
        (i for i, line in enumerate(lines) if line and not line.startswith(" " * 10)), len(lines)
    )
    return textwrap.dedent("\n".join(lines[:end]))


def _run(tmp_path, manifest, event):
    (tmp_path / "m.yaml").write_text(manifest)
    summary = tmp_path / "summary"
    summary.write_text("")
    env = {"PATH": "/usr/bin:/bin", "MANIFEST": "m.yaml", "PUBLISHED": NEWER, "IMAGE": IMAGE}
    env.update(GITHUB_EVENT_NAME=event, GITHUB_STEP_SUMMARY=str(summary))
    done = subprocess.run(
        ["bash", "-c", _script()],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    return done.returncode, done.stdout + done.stderr, summary.read_text()


@pytest.mark.parametrize("event", ["push", "pull_request", "workflow_dispatch"])
def test_a_pin_behind_the_build_is_a_warning_that_names_the_new_image(tmp_path, event):
    code, said, summary = _run(tmp_path, f"          image: {IMAGE}@{PINNED}\n", event)
    assert code == 0, said
    assert "::warning::" in said and NEWER in said
    assert "::error::" not in said
    assert "which is what this commit published" not in said
    assert f"{IMAGE}@{NEWER}" in summary


def test_the_pin_of_this_build_says_so_without_a_warning(tmp_path):
    code, said, summary = _run(tmp_path, f"          image: {IMAGE}@{NEWER}\n", "push")
    assert (code, summary) == (0, "")
    assert "which is what this commit published" in said and "::warning::" not in said


@pytest.mark.parametrize(
    "manifest", ["", f"          image: {IMAGE}:dev\n", f"          image: {IMAGE}@{PINNED}\n" * 2]
)
def test_a_manifest_without_exactly_one_digest_still_fails(tmp_path, manifest):
    code, said, _ = _run(tmp_path, manifest, "push")
    assert code == 1
    assert "expected exactly one digest-pinned image line" in said
