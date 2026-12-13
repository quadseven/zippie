"""Verify self-build companion docs, iOS parameterization, and setup-gomobile fallback."""

from __future__ import annotations

import os
import stat
import subprocess
from pathlib import Path

REPO = Path(__file__).resolve().parents[3]


def _read(relative_path: str) -> str:
    return (REPO / relative_path).read_text(encoding="utf-8")


def _missing(text: str, required: tuple[str, ...]) -> list[str]:
    return [item for item in required if item not in text]


def _sections(text: str) -> dict[str, str]:
    out: dict[str, str] = {}
    current: str | None = None
    fenced = False
    for line in text.splitlines():
        if line.startswith("```") or line.startswith("~~~"):
            fenced = not fenced
        if not fenced and line.startswith("## "):
            current = line[3:].strip()
            out[current] = ""
            continue
        if current is not None:
            out[current] += line + "\n"
    return out


def _write_stub_go(bin_dir: Path, gopath_dir: Path) -> None:
    stub = bin_dir / "go"
    stub.write_text(
        "#!/usr/bin/env bash\n"
        "set -euo pipefail\n"
        'case "${1:-}" in\n'
        '  list) echo "v0.0.0-20250101000000-deadbeefcafe" ;;\n'
        f'  env) echo "{gopath_dir}" ;;\n'
        "  version)\n"
        '    if [[ "${2:-}" == "-m" ]]; then\n'
        '      printf "\\tmod\\tgolang.org/x/mobile\\tv0.0.0-20250101000000-deadbeefcafe\\n"\n'
        "    else\n"
        '      echo "go version go1.24.0 linux/amd64"\n'
        "    fi\n"
        "    ;;\n"
        "  install)\n"
        '    tool="${2##*/}"\n'
        '    tool="${tool%%@*}"\n'
        '    printf "#!/usr/bin/env bash\\n" > "$GOBIN/$tool"\n'
        '    chmod +x "$GOBIN/$tool"\n'
        "    ;;\n"
        '  *) echo "unexpected go args: $*" >&2; exit 2 ;;\n'
        "esac\n",
        encoding="utf-8",
    )
    stub.chmod(stub.stat().st_mode | stat.S_IXUSR)


def _run_setup_gomobile(
    bin_dir: Path,
    runner_temp: Path | None,
) -> subprocess.CompletedProcess[str]:
    env = {
        "PATH": f"{bin_dir}:/usr/bin:/bin",
        "HOME": str(bin_dir),
    }
    if runner_temp is not None:
        env["RUNNER_TEMP"] = str(runner_temp)
    script = REPO / "companion" / "scripts" / "setup-gomobile.sh"
    cmd = f'source "{script}" && printf "GOBIN=%s\\nPATH=%s\\n" "$GOBIN" "$PATH"'
    return subprocess.run(
        ["bash", "-c", cmd],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )


def _parse_kv_output(stdout: str) -> dict[str, str]:
    parsed: dict[str, str] = {}
    for line in stdout.splitlines():
        if "=" in line:
            key, value = line.split("=", 1)
            parsed[key] = value
    return parsed


def test_readme_documents_tethering_fallback_and_source_build_status():
    sections = _sections(_read("README.md"))
    for heading in ("What it does", "Quick start", "How it works"):
        body = sections[heading]
        assert "Wi-Fi hotspot" in body, f"{heading} missing Wi-Fi hotspot"
        assert "RNDIS/NCM" in body, f"{heading} missing RNDIS/NCM"
        assert "travel/gl-mt3000/README.md" in body, f"{heading} missing MT3000 link"
    status = sections["Status"]
    assert (
        _missing(
            status,
            ("from source", "companion/README.md", "companion-android/README.md"),
        )
        == []
    )


def test_ios_companion_readme_covers_self_build_end_to_end():
    text = _read("companion/README.md")
    required = (
        "Xcode",
        "Go",
        "xcodegen",
        "gomobile",
        "Network Extensions",
        "App Groups",
        "Local.xcconfig.example",
        "Local.xcconfig",
        "DEVELOPMENT_TEAM",
        "ZIPPIE_BUNDLE_ID_PREFIX",
        "companion/scripts/setup-gomobile.sh",
        "companion/scripts/build-datapath-framework.sh",
        "xcodegen generate",
        "../docs/phone-setup.md",
        "../travel/gl-mt3000/README.md",
    )
    assert _missing(text, required) == []


def test_ios_project_and_entitlements_parameterize_local_signing():
    project_yml = _read("companion/project.yml")
    assert (
        _missing(
            project_yml,
            (
                'DEVELOPMENT_TEAM: "__APPLE_TEAM_ID__"',
                "ZIPPIE_BUNDLE_ID_PREFIX: app.zippie",
                'ZIPPIE_APP_BUNDLE_ID: "$(ZIPPIE_BUNDLE_ID_PREFIX).companion"',
                'ZIPPIE_APP_GROUP_ID: "group.$(ZIPPIE_APP_BUNDLE_ID)"',
                "Debug: Base.xcconfig",
                "Release: Base.xcconfig",
                'PRODUCT_BUNDLE_IDENTIFIER: "$(ZIPPIE_APP_BUNDLE_ID)"',
                'PRODUCT_BUNDLE_IDENTIFIER: "$(ZIPPIE_APP_BUNDLE_ID).tunnel"',
                'PRODUCT_BUNDLE_IDENTIFIER: "$(ZIPPIE_APP_BUNDLE_ID).widget"',
                'ZippieAppGroupIdentifier: "$(ZIPPIE_APP_GROUP_ID)"',
                'ZippieTunnelBundleIdentifier: "$(ZIPPIE_APP_BUNDLE_ID).tunnel"',
            ),
        )
        == []
    )
    assert '#include? "Local.xcconfig"' in _read("companion/Base.xcconfig")
    assert "DEVELOPMENT_TEAM = YOUR_APPLE_TEAM_ID" in _read("companion/Local.xcconfig.example")
    assert "companion/Local.xcconfig" in _read(".gitignore")


def test_ios_entitlements_and_extension_plists_use_build_settings():
    entitlements = (
        "companion/ZippieCompanionApp/ZippieCompanion.entitlements",
        "companion/ZippieCompanionTunnel/ZippieCompanionTunnel.entitlements",
        "companion/ZippieCompanionWidget/ZippieCompanionWidget.entitlements",
    )
    for rel_path in entitlements:
        text = _read(rel_path)
        assert "<string>$(ZIPPIE_APP_GROUP_ID)</string>" in text
        assert "<string>group.app.zippie.companion</string>" not in text

    for rel_path in (
        "companion/ZippieCompanionTunnel/Info.plist",
        "companion/ZippieCompanionWidget/Info.plist",
    ):
        text = _read(rel_path)
        assert "<key>ZippieAppGroupIdentifier</key>" in text
        assert "<string>$(ZIPPIE_APP_GROUP_ID)</string>" in text
        assert "<key>ZippieTunnelBundleIdentifier</key>" in text
        assert "<string>$(ZIPPIE_APP_BUNDLE_ID).tunnel</string>" in text


def test_android_readme_puts_self_build_before_operator_fleet_notes():
    text = _read("companion-android/README.md")
    required = (
        "JDK 17",
        "Android SDK",
        "26.3.11579264",
        "scripts/bind-datapath-aar.sh",
        "./gradlew assembleDebug",
        "adb install -r app/build/outputs/apk/debug/app-debug.apk",
        "network_security_config.xml",
        "<router-lan-ip>",
        "## Operator release and fleet deployment",
    )
    assert _missing(text, required) == []
    self_build_pos = text.index("./gradlew assembleDebug")
    operator_pos = text.index("## Operator release and fleet deployment")
    fleet_pos = text.index("ci/install-to-handsets.sh")
    assert self_build_pos < operator_pos < fleet_pos


def test_play_private_app_doc_explains_network_security_config_self_build():
    text = _read("docs/play-private-app.md")
    required = (
        "companion-android/app/src/main/res/xml/network_security_config.xml",
        "<router-lan-ip>",
        "Self-builders must update",
    )
    assert _missing(text, required) == []


def test_setup_gomobile_falls_back_to_mktemp_when_runner_temp_unset(tmp_path):
    bin_dir = tmp_path / "bin"
    gopath_dir = tmp_path / "gopath"
    bin_dir.mkdir()
    gopath_dir.mkdir()
    _write_stub_go(bin_dir, gopath_dir)

    result = _run_setup_gomobile(bin_dir, runner_temp=None)
    assert result.returncode == 0, result.stderr
    values = _parse_kv_output(result.stdout)
    gobin = Path(values["GOBIN"])
    assert gobin.name == "zippie-gomobile-bin"
    assert (gobin / "gomobile").is_file()
    assert (gobin / "gobind").is_file()
    assert values["PATH"].split(os.pathsep)[0] == str(gobin)


def test_setup_gomobile_respects_runner_temp_when_set(tmp_path):
    bin_dir = tmp_path / "bin"
    gopath_dir = tmp_path / "gopath"
    runner_temp = tmp_path / "runner-temp"
    bin_dir.mkdir()
    gopath_dir.mkdir()
    runner_temp.mkdir()
    _write_stub_go(bin_dir, gopath_dir)

    result = _run_setup_gomobile(bin_dir, runner_temp=runner_temp)
    assert result.returncode == 0, result.stderr
    values = _parse_kv_output(result.stdout)
    expected_gobin = runner_temp / "zippie-gomobile-bin"
    assert values["GOBIN"] == str(expected_gobin)
    assert (expected_gobin / "gomobile").is_file()
    assert (expected_gobin / "gobind").is_file()
