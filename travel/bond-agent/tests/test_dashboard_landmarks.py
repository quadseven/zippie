"""Verify semantic page landmarks and link card h2 headings in the Zippie Dashboard."""

from __future__ import annotations

import shutil
import subprocess
from html.parser import HTMLParser
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[3]
DASHBOARD_HTML = REPO / "dashboard" / "static" / "index.html"
DASHBOARD_LANDMARKS_JS_TEST = REPO / "dashboard" / "tests" / "dashboard_landmarks.mjs"
VOID_TAGS = frozenset({"meta", "link", "br", "hr", "img", "input"})


class _LandmarkParser(HTMLParser):
    """Record top-level landmarks inside .wrap and elements nested within <main>."""

    def __init__(self) -> None:
        super().__init__()
        self._stack: list[tuple[str, dict[str, str | None]]] = []
        self.wrap_children: list[tuple[str, str | None]] = []
        self.header_ids: list[str] = []
        self.main_ids: list[str] = []
        self.main_classes: list[str] = []
        self.main_count = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attr_map = dict(attrs)
        parent = self._stack[-1] if self._stack else None
        if parent and parent[0] == "div" and parent[1].get("class") == "wrap":
            self.wrap_children.append((tag, attr_map.get("class")))
        if tag == "main":
            self.main_count += 1
        self._record_descendant(tag, attr_map)
        if tag not in VOID_TAGS:
            self._stack.append((tag, attr_map))

    def handle_endtag(self, tag: str) -> None:
        if self._stack and self._stack[-1][0] == tag:
            self._stack.pop()

    def _record_descendant(self, tag: str, attr_map: dict[str, str | None]) -> None:
        ancestors = {t for t, _ in self._stack}
        elem_id = attr_map.get("id")
        if "header" in ancestors and elem_id:
            self.header_ids.append(elem_id)
        if "main" in ancestors:
            if elem_id:
                self.main_ids.append(elem_id)
            cls = attr_map.get("class") or ""
            self.main_classes.extend(cls.split())


def _parse_landmarks() -> _LandmarkParser:
    parser = _LandmarkParser()
    parser.feed(DASHBOARD_HTML.read_text(encoding="utf-8"))
    return parser


def test_dashboard_wrap_declares_top_level_header_main_footer_landmarks():
    parser = _parse_landmarks()

    assert parser.main_count == 1
    assert parser.wrap_children == [
        ("header", "banner"),
        ("main", None),
        ("footer", "foot"),
    ]
    assert "headline" in parser.header_ids


def test_dashboard_main_wraps_content_notice_and_live_regions():
    parser = _parse_landmarks()

    assert "economy" in parser.main_ids
    assert "links" in parser.main_ids
    assert "notice" in parser.main_ids
    assert "live-polite" in parser.main_ids
    assert "live-assertive" in parser.main_ids
    assert "graph-card" in parser.main_classes


def test_dashboard_link_name_css_resets_heading_margin():
    html = DASHBOARD_HTML.read_text(encoding="utf-8")

    assert ".link-name { margin: 0; font-weight: 600; font-size: 15.5px; }" in html


def test_dashboard_landmarks_and_link_headings_via_node():
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is not installed in this environment")

    done = subprocess.run(
        [node, str(DASHBOARD_LANDMARKS_JS_TEST)],
        capture_output=True,
        text=True,
        check=False,
    )

    assert done.returncode == 0, done.stdout + done.stderr
