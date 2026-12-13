"""Verify dashboard multi-metric caching, history prepend-merge, and zero tab refetches."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[3]
DASHBOARD_HTML = REPO / "dashboard" / "static" / "index.html"
DASHBOARD_SERIES_JS_TEST = REPO / "dashboard" / "tests" / "dashboard_series.mjs"


def _extract_inline_script(html: str) -> str:
    open_tag = "<script>"
    close_tag = "</script>"
    start = html.find(open_tag)
    end = -1 if start == -1 else html.find(close_tag, start + len(open_tag))
    assert start != -1 and end != -1, "inline <script> missing from dashboard HTML"
    return html[start + len(open_tag) : end]


def test_select_tab_switches_metrics_locally_without_refetching_series():
    script = _extract_inline_script(DASHBOARD_HTML.read_text(encoding="utf-8"))
    start = script.find("function selectTab(")
    end = script.find("tabs.forEach((btn) => {", start)
    assert start != -1 and end != -1
    select_tab_body = script[start:end]

    assert "seedSeries(" not in select_tab_body
    assert "new Map()" not in select_tab_body
    assert "updateGraphHead(lastPaths)" in select_tab_body


def test_dashboard_series_caching_and_history_merge_via_node():
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is not installed in this environment")

    done = subprocess.run(
        [node, str(DASHBOARD_SERIES_JS_TEST)],
        capture_output=True,
        text=True,
        check=False,
    )

    assert done.returncode == 0, done.stdout + done.stderr
