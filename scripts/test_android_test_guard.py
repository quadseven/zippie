"""The Android job fails when no test ran, and only then (#679).

Gradle says BUILD SUCCESSFUL for a module without tests, so the "Unit tests" step
of check.android.yml counts the tests in the reports. Its first version asked
`find ... | read`. `read` ends after one name, and with `pipefail` the step then
failed whenever `find` still had names to write: "no tests actually ran", after
all of them had passed.

This runs the step's own script with a stand-in for gradle.

`python3 scripts/test_android_test_guard.py`, stdlib only.
"""

from __future__ import annotations

import re
import subprocess
import tempfile
import textwrap
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
WORKFLOW = REPO / ".github" / "workflows" / "check.android.yml"
REPORTS = Path("app/build/test-results/testDebugUnitTest")
# More than a pipe holds: 64 KiB on Linux, and one path is over 80 bytes long.
MANY = 2048


def step_script() -> str:
    text = WORKFLOW.read_text(encoding="utf-8")
    found = re.search(
        r"^      - name: Unit tests\n        run: \|\n((?: {10}.*\n|\n)+)", text, re.M
    )
    if not found:
        raise AssertionError("check.android.yml has no `Unit tests` step")
    return textwrap.dedent(found.group(1))


def report(tests: int) -> str:
    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        f'<testsuite name="app.Example" tests="{tests}" skipped="0" failures="0">\n'
        "</testsuite>\n"
    )


class CountsWhatRan(unittest.TestCase):
    def run_step(self, reports: list[str] | None, gradle: int = 0) -> tuple[int, str]:
        """The step's exit code and output, after a gradle that left `reports`."""
        with tempfile.TemporaryDirectory() as tmp:
            app = Path(tmp)
            gradlew = app / "gradlew"
            gradlew.write_text(f"#!/bin/sh\nexit {gradle}\n", encoding="utf-8")
            gradlew.chmod(0o755)
            if reports is not None:
                (app / REPORTS).mkdir(parents=True)
                for n, text in enumerate(reports):
                    name = f"TEST-app.zippie.companion.ExampleOfALongName{n:05}Test.xml"
                    (app / REPORTS / name).write_text(text, encoding="utf-8")
            done = subprocess.run(
                ["bash", "-e", "-c", step_script()],
                cwd=app,
                env={"PATH": "/usr/bin:/bin", "RUNNER_TEMP": tmp},
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                timeout=60,
                check=False,
            )
        return done.returncode, done.stdout

    def test_many_reports_are_counted_and_not_called_missing(self):
        # Several times: the old fault depended on which process was faster.
        for _ in range(5):
            code, said = self.run_step([report(2)] * MANY)
            self.assertEqual(code, 0, said)
            self.assertIn("executed 4096 tests", said)

    def test_one_report_is_enough(self):
        code, said = self.run_step([report(3)])
        self.assertEqual(code, 0, said)
        self.assertIn("executed 3 tests", said)

    def test_no_result_directory_fails(self):
        code, said = self.run_step(None)
        self.assertNotEqual(code, 0)
        self.assertIn("no test result XML", said)

    def test_an_empty_result_directory_fails(self):
        code, said = self.run_step([])
        self.assertNotEqual(code, 0)
        self.assertIn("no test result XML", said)

    def test_reports_of_zero_tests_fail(self):
        code, said = self.run_step([report(0)] * 3)
        self.assertNotEqual(code, 0)
        self.assertIn("reports zero tests", said)

    def test_a_failed_gradle_run_fails_whatever_the_reports_say(self):
        code, _ = self.run_step([report(2)], gradle=1)
        self.assertNotEqual(code, 0)


if __name__ == "__main__":
    unittest.main()
