"""The agent suite runs in two CI jobs. What the first leaves out, the second runs."""

from __future__ import annotations

import re
from pathlib import Path

TESTS = Path(__file__).resolve().parent
WORKFLOW = TESTS.parents[2] / ".github/workflows/check.agent-tests.yml"


def test_a_file_left_out_of_one_job_runs_in_the_other():
    text = WORKFLOW.read_text(encoding="utf-8")
    commands = {
        job: re.search(rf"^  {job}:\n.*?^      test-cmd: (.+?)$", text, re.MULTILINE | re.DOTALL)[1]
        for job in ("pytest", "pytest-engines")
    }
    left_out = re.findall(r"--ignore=(tests/\w+\.py)", commands["pytest"])
    run = re.findall(r"(?<!=)\b(tests/\w+\.py)", commands["pytest-engines"])
    assert left_out
    assert sorted(left_out) == sorted(run)
    assert "--ignore" not in commands["pytest-engines"]
    assert all((TESTS.parent / name).is_file() for name in run)
