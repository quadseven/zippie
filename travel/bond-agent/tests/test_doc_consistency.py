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


def test_android_readme_matches_gradle_sdk_agp_and_wrapper_versions():
    app_gradle = _read("companion-android/app/build.gradle.kts")
    root_gradle = _read("companion-android/build.gradle.kts")
    wrapper = _read("companion-android/gradle/wrapper/gradle-wrapper.properties")
    readme = _read("companion-android/README.md")

    compile_sdk = _extract_group(r"compileSdk\s*=\s*(\d+)", app_gradle, "compileSdk")
    target_sdk = _extract_group(r"targetSdk\s*=\s*(\d+)", app_gradle, "targetSdk")
    agp_version = _extract_group(
        r'id\("com\.android\.application"\)\s+version\s+"([^"]+)"',
        root_gradle,
        "AGP version",
    )
    gradle_version = _extract_group(
        r"gradle-([0-9.]+)-bin\.zip",
        wrapper,
        "Gradle wrapper version",
    )

    assert f"compileSdk = {compile_sdk}" in readme
    assert f"targetSdk = {target_sdk}" in readme
    assert f"AGP {agp_version}" in readme
    assert f"Gradle {gradle_version}" in readme
    assert "platform 34" not in readme
    assert "AGP 8.5" not in readme
    assert "Gradle 8.9" not in readme
    assert "/etc/zippie/state/console_token" in readme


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


def test_readme_links_context_before_how_it_works():
    text = _read("README.md")
    context_pos = text.find("[CONTEXT.md](CONTEXT.md)")
    how_pos = text.find("## How it works")
    assert context_pos != -1, "README.md must link CONTEXT.md"
    assert how_pos != -1, "README.md missing ## How it works"
    assert context_pos < how_pos, "CONTEXT.md link must appear before ## How it works"


def test_context_distinguishes_home_transport_and_fleet_hub():
    text = _read("CONTEXT.md")
    assert "**home transport** (`zippie-home`)" in text
    assert "**fleet hub** (`zippie-hub`)" in text
    assert "**home hub**" not in text


def test_router_scripts_omit_retired_telemetry_and_ssm():
    deploy = _read("scripts/deploy-openwrt.sh")
    wrapper = _read("travel/gl-mt3000/zippie.wrapper")
    assert ":8787/" in deploy
    assert "custom.zippie." not in deploy
    assert "aws ssm get-parameter" not in wrapper
    assert "DD_API_KEY" not in wrapper


def test_maintainer_scope_notes_and_generic_path_examples():
    tailnet = _read("docs/tailnet-home.md")
    oke = _read("deploy/oke/README.md")
    state = _read("docs/state-of-play.md")
    paths = _read("docs/path-selection.md")
    assert "maintainer" in tailnet.lower() and "self-hosted" in tailnet.lower()
    assert "maintainer" in oke.lower() and "prerequisite" in oke.lower()
    assert "maintainer" in state.lower() and "reference deployment" in state.lower()
    assert "Co-operator" not in paths


def test_mt3000_readme_matches_pinned_runtime_and_deploy_flags():
    readme = _read("travel/gl-mt3000/README.md")
    assert "scripts/install-runtime.sh" in readme
    assert "BatchMode=yes" in readme
    assert "/etc/dropbear/authorized_keys" in readme
    assert "~/identity.toml" in readme
    assert "--client-bundle" in readme
    assert "opkg install python3-light" not in readme
    assert "uv pip install --target" not in readme


def test_rebuild_guide_matches_first_boot_and_deploy_behavior():
    guide = _read("docs/rebuild-from-clean-openwrt.md")
    assert "TS_AUTHKEY=...          # optional" in guide
    assert "TS_HOSTNAME=...         # optional" in guide
    assert "~/identity.toml" in guide
    assert "--client-bundle" in guide
    assert "--allow-dirty" in guide
    wifi_sta_pos = guide.index("uci set network.wwan=interface")
    laptop_verify_pos = guide.index("curl https://ifconfig.me")
    assert wifi_sta_pos < laptop_verify_pos, (
        "Wi-Fi WAN station setup must appear before laptop bonded-traffic verification"
    )


def test_first_boot_release_gate_is_scoped_to_base_phase():
    script = _read("scripts/openwrt-first-boot.sh")
    base_pos = script.index("base() {")
    gate_pos = script.index('case "${release}" in')
    secrets_pos = script.index("secrets() {")
    assert base_pos < gate_pos < secrets_pos, (
        "openwrt-first-boot.sh release gate must live inside base(), not before secrets()"
    )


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
