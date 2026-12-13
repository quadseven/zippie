"""Verify WAI-ARIA tabs semantics and keyboard navigation in the Zippie Dashboard."""

from __future__ import annotations

import shutil
import subprocess
from html.parser import HTMLParser
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[3]
DASHBOARD_HTML = REPO / "dashboard" / "static" / "index.html"
DASHBOARD_TABS_JS_TEST = REPO / "dashboard" / "tests" / "dashboard_tabs.mjs"


class _TabMarkupParser(HTMLParser):
    """Collect tablist buttons and tabpanel descendants from dashboard HTML."""

    def __init__(self) -> None:
        super().__init__()
        self.tabs: list[dict[str, str | None]] = []
        self.panel_attrs: dict[str, str | None] | None = None
        self.panel_classes: list[str] = []
        self._panel_depth = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attr_map = dict(attrs)
        if tag == "button" and attr_map.get("role") == "tab":
            self.tabs.append(attr_map)
        if tag == "div" and attr_map.get("id") == "chart-panel":
            self.panel_attrs = attr_map
            self._panel_depth = 1
            return
        if self._panel_depth > 0:
            self._panel_depth += 1
            cls = attr_map.get("class") or ""
            self.panel_classes.extend(cls.split())

    def handle_endtag(self, tag: str) -> None:
        if self._panel_depth > 0:
            self._panel_depth -= 1


def _parse_dashboard_tabs() -> _TabMarkupParser:
    parser = _TabMarkupParser()
    parser.feed(DASHBOARD_HTML.read_text(encoding="utf-8"))
    return parser


def test_dashboard_tab_buttons_declare_aria_controls_ids_and_roving_tabindex():
    parser = _parse_dashboard_tabs()
    observed = [
        (
            t.get("id"),
            t.get("type"),
            t.get("aria-controls"),
            t.get("aria-selected"),
            t.get("tabindex"),
            t.get("data-metric"),
        )
        for t in parser.tabs
    ]

    assert observed == [
        ("tab-throughput", "button", "chart-panel", "true", "0", "throughput"),
        ("tab-rtt", "button", "chart-panel", "false", "-1", "rtt"),
        ("tab-loss", "button", "chart-panel", "false", "-1", "loss"),
    ]


def test_dashboard_chart_region_is_wrapped_in_labeled_tabpanel():
    parser = _parse_dashboard_tabs()

    assert parser.panel_attrs == {
        "id": "chart-panel",
        "role": "tabpanel",
        "aria-labelledby": "tab-throughput",
    }
    assert "graph-head" in parser.panel_classes
    assert "chart-wrap" in parser.panel_classes


def test_dashboard_tabs_keyboard_and_click_behavior_via_node():
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is not installed in this environment")

    done = subprocess.run(
        [node, str(DASHBOARD_TABS_JS_TEST)],
        capture_output=True,
        text=True,
        check=False,
    )

    assert done.returncode == 0, done.stdout + done.stderr
