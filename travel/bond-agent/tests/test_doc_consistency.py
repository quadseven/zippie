"""Guard cross-document and code-to-doc consistency across repository docs.

Runs in the agent pytest suite and on every pull request without pytest from
.github/workflows/check.operator-hosts.yml:
`python3 travel/bond-agent/tests/test_doc_consistency.py`.
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[3]


def _read(relative_path: str) -> str:
    return (REPO / relative_path).read_text(encoding="utf-8")


def _extract_group(pattern: str, text: str, label: str) -> str:
    match = re.search(pattern, text)
    assert match is not None, f"could not find {label}"
    return match.group(1)


def test_ios_target_matches_project_yml_and_package_swift():
    project_ver = _extract_group(
        r'iOS:\s*"(\d+\.\d+)"',
        _read("companion/project.yml"),
        "iOS deploymentTarget in companion/project.yml",
    )
    package_major = _extract_group(
        r"\.iOS\(\.v(\d+)\)",
        _read("companion/ZippieCompanionKit/Package.swift"),
        ".iOS(.vN) in Package.swift",
    )
    product_ver = _extract_group(
        r"- iOS (\d+(?:\.\d+)?)\+",
        _read("companion/PRODUCT.md"),
        "iOS constraint in companion/PRODUCT.md",
    )
    assert project_ver == "16.0", f"unexpected project.yml iOS target: {project_ver}"
    assert package_major == "16", f"unexpected Package.swift iOS major: {package_major}"
    assert product_ver == "16.0", f"companion/PRODUCT.md iOS target drift: {product_ver}"


def test_ios_product_doc_uses_router_proximity_not_ssid():
    text = _read("companion/PRODUCT.md")
    assert "RouterProximity" in text
    assert "SSID-based" not in text


def test_example_config_matches_models_route_default():
    models_text = _read("travel/bond-agent/zippie/models.py")
    example_text = _read("configs/examples/zippie.toml")
    assert "datapath: Datapath = Datapath.ROUTE" in models_text
    assert 'datapath = "route"' in example_text
    assert "Datapath.ROUTE" in example_text
    assert 'datapath = "packet"' in example_text


def test_architecture_docs_reconcile_route_and_packet_modes():
    arch = _read("ARCHITECTURE.md")
    ops = _read("docs/architecture.md")
    readme = _read("README.md")
    assert 'datapath = "route"' in arch and 'datapath = "packet"' in arch
    assert 'datapath = "route"' in ops and 'datapath = "packet"' in ops
    assert 'datapath = "route"' in readme and 'datapath = "packet"' in readme
    assert "One TCP stream still rides one path within" not in arch


def test_retired_android_and_context_banners_stay_removed():
    android_readme = _read("companion-android/README.md")
    context = _read("CONTEXT.md")
    assert "NOT YET RUN ON A DEVICE" not in android_readme
    assert "0.1.0-157-735a31b" in android_readme
    assert "195" in android_readme
    assert "a versionCode that clears 157" not in context


def test_mdm_doc_reflects_inactive_headwind_and_retired_fleet():
    text = _read("docs/android-device-management.md")
    assert "In use today" not in text
    assert "OPEN, in use today" not in text
    assert "devices: 0" in text
    assert "2026-10-16" in text


def test_state_of_play_has_current_summary_and_historical_labels():
    text = _read("docs/state-of-play.md")
    current_pos = text.find("## Current status")
    hist_pos = text.find("## Historical snapshot:")
    assert current_pos != -1, "missing ## Current status section"
    assert hist_pos != -1, "missing ## Historical snapshot: section"
    assert current_pos < hist_pos, "current status must precede historical snapshots"


def _run_all() -> int:
    failed = 0
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            try:
                fn()
                print(f"ok   {name}")
            except Exception as exc:  # noqa: BLE001 - report every test, then fail
                failed += 1
                print(f"FAIL {name}: {exc}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(_run_all())
