"""Verify keyboard scrubbing, live readout, and data table accessibility in the Zippie Dashboard."""

from __future__ import annotations

import shutil
import subprocess
from html.parser import HTMLParser
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[3]
DASHBOARD_HTML = REPO / "dashboard" / "static" / "index.html"
DASHBOARD_CHART_JS_TEST = REPO / "dashboard" / "tests" / "dashboard_chart_a11y.mjs"


class _ChartMarkupParser(HTMLParser):
    """Collect chart canvas, summary, toggle button, and data table markup."""

    def __init__(self) -> None:
        super().__init__()
        self.elements: dict[str, dict[str, str | None]] = {}
        self.table_tags: list[str] = []
        self._table_wrap_depth = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attr_map = dict(attrs)
        elem_id = attr_map.get("id")
        if elem_id:
            self.elements[elem_id] = attr_map
        if elem_id == "chart-table-wrap":
            self._table_wrap_depth = 1
            return
        if self._table_wrap_depth > 0:
            self._table_wrap_depth += 1
            self.table_tags.append(tag)

    def handle_endtag(self, tag: str) -> None:
        if self._table_wrap_depth > 0:
            self._table_wrap_depth -= 1


def _parse_chart_markup() -> _ChartMarkupParser:
    parser = _ChartMarkupParser()
    parser.feed(DASHBOARD_HTML.read_text(encoding="utf-8"))
    return parser


def _extract_inline_script(html: str) -> str:
    open_tag = "<script>"
    close_tag = "</script>"
    start = html.find(open_tag)
    end = -1 if start == -1 else html.find(close_tag, start + len(open_tag))
    assert start != -1 and end != -1, "inline <script> missing from dashboard HTML"
    return html[start + len(open_tag) : end]


def test_chart_canvas_declares_focusable_img_semantics_without_application_role():
    parser = _parse_chart_markup()
    chart = parser.elements["chart"]

    assert chart.get("tabindex") == "0"
    assert chart.get("role") == "img"
    assert chart.get("role") != "application"
    assert chart.get("aria-describedby") == "chart-summary"


def test_chart_css_defines_focus_visible_and_omits_undefined_muted_variable():
    html = DASHBOARD_HTML.read_text(encoding="utf-8")

    assert "canvas:focus-visible {" in html
    assert "outline: 2px solid var(--ink-dim);" in html
    assert "--muted" not in html


def test_chart_summary_and_toggleable_data_table_markup():
    parser = _parse_chart_markup()
    summary = parser.elements["chart-summary"]
    toggle = parser.elements["chart-table-toggle"]
    wrap = parser.elements["chart-table-wrap"]

    assert summary.get("class") == "sr-only"
    assert toggle.get("type") == "button"
    assert toggle.get("aria-expanded") == "false"
    assert toggle.get("aria-controls") == "chart-table-wrap"
    assert "hidden" in wrap
    assert parser.table_tags == ["table", "caption", "thead", "tbody"]


def test_dashboard_script_never_uses_inner_html():
    html = DASHBOARD_HTML.read_text(encoding="utf-8")
    script = _extract_inline_script(html)
    code_lines = [line for line in script.splitlines() if not line.lstrip().startswith("//")]

    assert all("innerHTML" not in line for line in code_lines)


def test_dashboard_chart_accessibility_behavior_via_node():
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is not installed in this environment")

    done = subprocess.run(
        [node, str(DASHBOARD_CHART_JS_TEST)],
        capture_output=True,
        text=True,
        check=False,
    )

    assert done.returncode == 0, done.stdout + done.stderr
