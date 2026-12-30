#!/usr/bin/env python3
"""Compare device status with the code and config in this checkout of main."""

from __future__ import annotations

import argparse
import importlib.util
import json
import os
import re
import subprocess
from pathlib import Path
from typing import Literal
from urllib.error import HTTPError, URLError
from urllib.parse import urlparse
from urllib.request import urlopen


REPO = Path(__file__).resolve().parents[1]
# What an install puts on the router. The fingerprint covers the Python package only,
# so these commits, and not the fingerprint, say whether an engine change waits.
ROUTER_PATHS = [
    ":(glob)travel/**",
    ":(glob,exclude)travel/**/*.md",
    ":(glob,exclude)travel/**/tests/**",
    ":(glob)scripts/deploy-openwrt.sh",
    ":(glob)scripts/lib/**",
]


def git(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(  # noqa: S603 - fixed program, and the commit is checked
        ["git", "-C", str(REPO), *args],  # noqa: S607
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )


def report_waiting(label: str, commit: object) -> None:
    """Say which merged changes are not on this device."""
    known = (
        isinstance(commit, str)
        and re.fullmatch(r"[0-9a-f]{7,40}", commit) is not None
        and git("merge-base", "--is-ancestor", commit, "HEAD").returncode == 0
    )
    if not known:
        # The device chose this text, so it is not repeated.
        print(
            f"::warning title=Merged, not installed::{label} does not name a commit of "
            "main, so this cannot say what waits"
        )
        return
    log = git("log", "--format=%h %s", f"{commit}..HEAD", "--", *ROUTER_PATHS)
    if log.returncode != 0:
        raise SystemExit(f"cannot read the history: {log.stderr.strip()}")
    waiting = log.stdout.splitlines()
    if not waiting:
        print(f"NOTHING WAITS {label}: it runs {commit}")
        return
    print(
        f"::warning title=Merged, not installed::{len(waiting)} merged changes are not "
        f"on {label}, which runs {commit}. A merge installs nothing: see "
        "deploy.travel-router.yml"
    )
    lines = [f"### Merged, not installed on {label}", "", f"It runs `{commit}`.", ""]
    lines += [f"- {line}" for line in waiting]
    print("\n".join(lines))
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a", encoding="utf-8") as out:
            out.write("\n".join(lines) + "\n")


def expected_values(repo: Path) -> tuple[str, str]:
    module_path = repo / "travel/bond-agent/zippie/build.py"
    spec = importlib.util.spec_from_file_location("checkout_build", module_path)
    if spec is None or spec.loader is None:
        raise ValueError(f"cannot load {module_path}")
    build = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(build)
    code = build.fingerprint(repo / "travel/bond-agent/zippie")
    config = build.normalized_config_fingerprint(repo / "travel/gl-mt3000/zippie.toml")
    return code, config


Outcome = Literal["MATCH", "DRIFT", "INVALID", "UNREACHABLE"]


def check_device(label: str, url: str, code: str, config: str) -> Outcome:
    if urlparse(url).scheme not in {"http", "https"}:
        print(f"INVALID {label}: status URL must use HTTP or HTTPS")
        return "INVALID"
    try:
        with urlopen(url, timeout=10) as response:  # noqa: S310 - operator-supplied URL
            status = json.load(response)
    except (HTTPError, URLError, TimeoutError, OSError) as exc:
        print(f"UNREACHABLE {label}: {type(exc).__name__}")
        print(
            f"::warning title=Device not reached::{label} did not answer, so nobody "
            "knows here what it runs. A merge installs nothing on it"
        )
        return "UNREACHABLE"
    except (ValueError, UnicodeError) as exc:
        print(f"INVALID {label}: malformed status ({type(exc).__name__})")
        return "INVALID"

    if not isinstance(status, dict):
        print(f"INVALID {label}: status is not an object")
        return "INVALID"
    reported_build = status.get("build")
    reported_code = (
        reported_build.get("fingerprint") if isinstance(reported_build, dict) else None
    )
    reported_config = status.get("config_repo_sha256")
    if not reported_code or not reported_config:
        print(f"INVALID {label}: missing build.fingerprint or config_repo_sha256")
        return "INVALID"

    report_waiting(
        label,
        reported_build.get("commit") if isinstance(reported_build, dict) else None,
    )
    differences = []
    if reported_code != code:
        differences.append(f"code device={reported_code} main={code}")
    if reported_config != config:
        differences.append(f"config device={reported_config} main={config}")
    if differences:
        print(f"DRIFT {label}: {', '.join(differences)}")
        return "DRIFT"
    print(f"MATCH {label}: code={code} config={config}")
    return "MATCH"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("urls", nargs="*", help="Device /api/status URLs")
    parser.add_argument(
        "--skip-unset",
        action="store_true",
        help="exit 0 with a warning, not a usage error, when no status URL is configured",
    )
    parser.add_argument(
        "--waiting",
        action="store_true",
        help="after a merge: say what is not installed yet, and do not fail on drift",
    )
    args = parser.parse_args(argv)
    urls = args.urls or os.environ.get("ZIPPIE_STATUS_URLS", "").split()
    if not urls and args.skip_unset:
        # Nothing was compared, so no drift was found or ruled out. Say so as a
        # warning on the run rather than fail it: an unset secret is a setup
        # gap, not a device out of step with main.
        print("NOT CONFIGURED: no status URL is set, so no device was compared")
        print(
            "::warning title=Device drift not checked::ZIPPIE_STATUS_URLS is empty, "
            "so no device was compared with main"
        )
        return 0
    if not urls:
        parser.error("supply status URLs or set ZIPPIE_STATUS_URLS")
    try:
        code, config = expected_values(REPO)
    except (OSError, ValueError) as exc:
        parser.error(f"cannot read checkout: {exc}")
    outcomes = [
        check_device(f"device-{index}", url, code, config)
        for index, url in enumerate(urls, 1)
    ]
    compared = outcomes.count("MATCH") + outcomes.count("DRIFT")
    print(f"Compared {compared} of {len(urls)} configured targets")
    if "INVALID" in outcomes:
        return 2
    return 2 if "DRIFT" in outcomes and not args.waiting else 0


if __name__ == "__main__":
    raise SystemExit(main())
