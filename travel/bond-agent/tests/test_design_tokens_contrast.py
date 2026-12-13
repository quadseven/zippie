"""Contrast guards for shared design tokens and the router dashboard.

WCAG 2.2 SC 1.4.3 requires at least 4.5:1 contrast for normal-size text.
`design/generate.py --check` enforces this for shared tokens in CI; these
tests pin the contrast arithmetic itself and guard the standalone dashboard
stylesheet against regressions (low-contrast `--ink-faint`, container opacity
on down/standby cards, and undefined `--muted` tooltip variables).
"""

from __future__ import annotations

import copy
import importlib.util
import re
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[3]
GENERATE_PY = REPO / "design" / "generate.py"
DASHBOARD_HTML = REPO / "dashboard" / "static" / "index.html"


def _load_generate():
    spec = importlib.util.spec_from_file_location("zippie_design_generate", GENERATE_PY)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_contrast_ratio_matches_wcag_reference_pairs():
    gen = _load_generate()
    assert gen.contrast_ratio("#000000", "#FFFFFF") == pytest.approx(21.0, abs=0.01)
    assert gen.contrast_ratio("#FFFFFF", "#FFFFFF") == pytest.approx(1.0, abs=0.01)
    # New tertiary tokens against ground and raised in light and dark themes.
    assert gen.contrast_ratio("#6E717A", "#FBFBFB") == pytest.approx(4.71, abs=0.02)
    assert gen.contrast_ratio("#6E717A", "#FFFFFF") == pytest.approx(4.88, abs=0.02)
    assert gen.contrast_ratio("#828792", "#0E0E0E") == pytest.approx(5.36, abs=0.02)
    assert gen.contrast_ratio("#828792", "#1B1B1B") == pytest.approx(4.78, abs=0.02)


def test_current_design_tokens_pass_wcag_aa_contrast():
    gen = _load_generate()
    assert gen.check_contrast() == []


def test_check_contrast_rejects_previous_low_contrast_tertiary_tokens():
    gen = _load_generate()
    stale = copy.deepcopy(gen.TOKENS)
    stale["color"]["tertiary"]["light"] = "#8C8F99"
    stale["color"]["tertiary"]["dark"] = "#737882"
    failures = gen.check_contrast(stale)
    assert len(failures) == 4
    assert any("light color.tertiary (#8C8F99) on color.ground" in f for f in failures)
    assert any("light color.tertiary (#8C8F99) on color.raised" in f for f in failures)
    assert any("dark color.tertiary (#737882) on color.ground" in f for f in failures)
    assert any("dark color.tertiary (#737882) on color.raised" in f for f in failures)


def test_dashboard_css_tokens_and_inactive_cards_meet_wcag_aa():
    gen = _load_generate()
    html = DASHBOARD_HTML.read_text()

    def _var(name: str) -> str:
        m = re.search(rf"--{re.escape(name)}:\s*(#[0-9A-Fa-f]{{6}})\s*;", html)
        assert m is not None, f"missing CSS custom property --{name}"
        return m.group(1)

    ground = _var("ground")
    panel = _var("panel")
    panel_recessed = _var("panel-recessed")
    panel_raised = _var("panel-raised")
    ink_faint = _var("ink-faint")
    ink_dim = _var("ink-dim")
    ink = _var("ink")
    down = _var("down")

    # Night-time dark slate surfaces must remain dark.
    assert ground == "#0E1319"
    assert panel == "#151C25"
    assert panel_recessed == "#121820"

    for fg_name, fg in (
        ("ink-faint", ink_faint),
        ("ink-dim", ink_dim),
        ("ink", ink),
        ("down", down),
    ):
        for bg_name, bg in (
            ("ground", ground),
            ("panel", panel),
            ("panel-recessed", panel_recessed),
            ("panel-raised", panel_raised),
        ):
            ratio = gen.contrast_ratio(fg, bg)
            assert ratio >= 4.5, (
                f"--{fg_name} ({fg}) on --{bg_name} ({bg}) is {ratio:.2f}:1 < 4.5:1"
            )

    # Container opacity must not be applied to down or standby link cards.
    for selector in (r"\.link\.is-down", r"\.link\.is-standby"):
        m = re.search(rf"{selector}\s*\{{([^}}]*)\}}", html)
        assert m is not None, f"missing CSS rule for {selector}"
        assert "opacity" not in m.group(1), f"{selector} must not use container opacity"

    # Undefined --muted variable must not appear in the dashboard stylesheet.
    assert "var(--muted)" not in html
