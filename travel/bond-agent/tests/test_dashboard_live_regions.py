"""Verify polite and assertive live regions across Dashboard and Hub surfaces."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[3]
DASHBOARD_HTML = REPO / "dashboard" / "static" / "index.html"
HUB_HTML = REPO / "hub" / "static" / "index.html"
HUB_CSS = REPO / "hub" / "static" / "hub.css"
OKE_HUB_DIR = REPO / "deploy" / "oke" / "zippie-hub" / "hub-app"
DASHBOARD_JS_TEST = REPO / "dashboard" / "tests" / "dashboard_live_regions.mjs"

POLITE_TAG = (
    '<div id="live-polite" class="sr-only" role="status" aria-live="polite" aria-atomic="true">'
    "</div>"
)
ASSERTIVE_TAG = (
    '<div id="live-assertive" class="sr-only" role="alert" aria-live="assertive"'
    ' aria-atomic="true"></div>'
)


@pytest.mark.parametrize(
    "html_path",
    [
        DASHBOARD_HTML,
        HUB_HTML,
        OKE_HUB_DIR / "index.html",
    ],
    ids=["dashboard", "hub", "oke-hub"],
)
def test_initial_html_mounts_polite_and_assertive_live_regions(html_path):
    html = html_path.read_text(encoding="utf-8")

    assert POLITE_TAG in html
    assert ASSERTIVE_TAG in html


@pytest.mark.parametrize(
    "style_path",
    [
        DASHBOARD_HTML,
        HUB_CSS,
        OKE_HUB_DIR / "hub.css",
    ],
    ids=["dashboard-inline-css", "hub-css", "oke-hub-css"],
)
def test_sr_only_utility_class_is_defined(style_path):
    text = style_path.read_text(encoding="utf-8")

    assert ".sr-only {" in text
    assert "clip: rect(0, 0, 0, 0);" in text


def test_dashboard_preserves_heading_and_tooltip_aria_live_off():
    html = DASHBOARD_HTML.read_text(encoding="utf-8")

    assert '<h1 id="headline">Connecting…</h1>' in html
    assert '<div class="tip" id="tip" hidden role="status" aria-live="off"></div>' in html


def test_hub_preserves_heading_semantics():
    html = HUB_HTML.read_text(encoding="utf-8")

    assert '<h1 id="headline">Loading</h1>' in html


def test_dashboard_live_region_transitions_via_node():
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is not installed in this environment")

    done = subprocess.run(
        [node, str(DASHBOARD_JS_TEST)],
        capture_output=True,
        text=True,
        check=False,
    )

    assert done.returncode == 0, done.stdout + done.stderr
