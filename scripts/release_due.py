"""Check the scheduled app against the last run that actually delivered it."""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from pathlib import Path


def api(path: str) -> dict:
    response = subprocess.run(
        ["gh", "api", f"repos/{os.environ['GITHUB_REPOSITORY']}/actions/{path}"],
        check=True,
        capture_output=True,
        timeout=20,
    )
    return json.loads(response.stdout)


def last_delivery(workflow: str, delivery: str, read=api) -> str | None:
    # Successful checks can skip delivery. Manual throwaway builds do too.
    page = 1
    while True:
        runs = read(
            f"workflows/{workflow}/runs?branch=main&status=success&per_page=100&page={page}"
        )["workflow_runs"]
        for run in runs:
            jobs = read(f"runs/{run['id']}/jobs")["jobs"]
            if any(
                job["name"] == delivery and job["conclusion"] == "success"
                for job in jobs
            ):
                return run["head_sha"]
        if len(runs) < 100:
            return None
        page += 1


def build_paths(workflow: Path) -> list[str]:
    # The signing checkout ends with support files for git and package resolution.
    checkout = workflow.read_text().split("            /.gitignore\n", 1)[0]
    patterns = checkout.rsplit("          sparse-checkout: |\n", 1)[1].split()
    if not patterns or f".github/workflows/{workflow.name}" not in patterns:
        raise ValueError("missing build paths")
    return patterns


def changed(base: str, patterns: list[str], repo: Path) -> bool:
    if not re.fullmatch("[0-9a-f]{40}", base):
        return True
    paths = [
        ":(exclude,glob)" + p[1:] if p.startswith("!") else ":(glob)" + p
        for p in patterns
    ]
    # A deleted or renamed input matters too. Only a clean diff can skip delivery.
    result = subprocess.run(
        ["git", "diff", "--quiet", "--no-renames", base, "HEAD", "--", *paths],
        cwd=repo,
        timeout=60,
        check=False,
    )
    if result.returncode not in (0, 1):
        print("::warning::Cannot compare release history. Building.")
    return result.returncode != 0


def due(workflow: Path, delivery: str) -> bool:
    if os.environ["GITHUB_EVENT_NAME"] == "workflow_dispatch":
        return True
    try:
        base = last_delivery(workflow.name, delivery)
        return not base or changed(base, build_paths(workflow), Path.cwd())
    except (
        OSError,
        subprocess.SubprocessError,
        ValueError,
        KeyError,
        TypeError,
        IndexError,
    ) as error:
        print(
            f"::warning::Release history unavailable ({type(error).__name__}). Building."
        )
        return True


if __name__ == "__main__":
    build = due(Path(sys.argv[1]), sys.argv[2])
    message = (
        "Release requested"
        if build
        else "No build: app inputs unchanged since the last delivery"
    )
    print(message)
    with open(os.environ["GITHUB_STEP_SUMMARY"], "a") as summary:
        print(message, file=summary)
    with open(os.environ["GITHUB_OUTPUT"], "a") as output:
        print(f"build={str(build).lower()}", file=output)
