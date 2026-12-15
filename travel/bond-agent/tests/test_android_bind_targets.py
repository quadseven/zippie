"""Verify Android gomobile bind target scoping and Gradle ABI filter alignment."""

from __future__ import annotations

import shutil
import stat
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[3]
BIND_SCRIPT = REPO / "companion-android" / "scripts" / "bind-datapath-aar.sh"
SETUP_SCRIPT = REPO / "companion" / "scripts" / "setup-gomobile.sh"
GRADLE_FILE = REPO / "companion-android" / "app" / "build.gradle.kts"


def _write_stub_go(
    bin_dir: Path,
    gopath_dir: Path,
    call_log: Path,
    omit_abis: tuple[str, ...] = (),
) -> None:
    """Write a stub `go` whose `go install` emits a stub `gomobile` producing a zip AAR."""
    gomobile_py = bin_dir / "_stub_gomobile.py"
    gomobile_py.write_text(
        "import json\n"
        "import sys\n"
        "import zipfile\n"
        "from pathlib import Path\n"
        "\n"
        "TARGET_TO_ABIS = {\n"
        '    "android": ["arm64-v8a", "armeabi-v7a", "x86", "x86_64"],\n'
        '    "android/arm64": ["arm64-v8a"],\n'
        '    "android/arm": ["armeabi-v7a"],\n'
        '    "android/386": ["x86"],\n'
        '    "android/amd64": ["x86_64"],\n'
        "}\n"
        "args = sys.argv[1:]\n"
        f"Path({str(call_log)!r}).write_text(json.dumps(args), encoding='utf-8')\n"
        "target = None\n"
        "out = None\n"
        "i = 0\n"
        "while i < len(args):\n"
        '    if args[i].startswith("-target="):\n'
        '        target = args[i].split("=", 1)[1]\n'
        '    elif args[i] == "-o" and i + 1 < len(args):\n'
        "        out = Path(args[i + 1])\n"
        "        i += 1\n"
        "    i += 1\n"
        "assert target is not None and out is not None, f'missing flags: {args}'\n"
        f"omit = set({list(omit_abis)!r})\n"
        "classes_jar = out.parent / '_classes.jar'\n"
        "with zipfile.ZipFile(classes_jar, 'w') as zf:\n"
        "    zf.writestr('mobile/Mobile.class', b'stub')\n"
        "with zipfile.ZipFile(out, 'w') as zf:\n"
        "    zf.write(classes_jar, 'classes.jar')\n"
        "    for token in target.split(','):\n"
        "        for abi in TARGET_TO_ABIS.get(token, []):\n"
        "            if abi not in omit:\n"
        "                zf.writestr(f'jni/{abi}/libgojni.so', b'elf')\n"
        "classes_jar.unlink()\n",
        encoding="utf-8",
    )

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
        '    if [[ "$tool" == "gomobile" ]]; then\n'
        f'      printf "#!/usr/bin/env bash\\nexec \\"{sys.executable}\\" \\"{gomobile_py}\\" \\"\\$@\\"\\n" > "$GOBIN/$tool"\n'
        "    else\n"
        '      printf "#!/usr/bin/env bash\\n" > "$GOBIN/$tool"\n'
        "    fi\n"
        '    chmod +x "$GOBIN/$tool"\n'
        "    ;;\n"
        '  *) echo "unexpected go args: $*" >&2; exit 2 ;;\n'
        "esac\n",
        encoding="utf-8",
    )
    stub.chmod(stub.stat().st_mode | stat.S_IXUSR)


def _stage_workspace(tmp_path: Path) -> Path:
    """Copy bind-datapath-aar.sh and setup-gomobile.sh into an isolated workspace."""
    workspace = tmp_path / "repo"
    script_dst = workspace / "companion-android" / "scripts" / "bind-datapath-aar.sh"
    setup_dst = workspace / "companion" / "scripts" / "setup-gomobile.sh"
    (workspace / "travel" / "datapath-go" / "mobile").mkdir(parents=True)
    script_dst.parent.mkdir(parents=True)
    setup_dst.parent.mkdir(parents=True)
    shutil.copy2(BIND_SCRIPT, script_dst)
    shutil.copy2(SETUP_SCRIPT, setup_dst)
    return workspace


def _run_bind(
    tmp_path: Path,
    targets: str | None = None,
    omit_abis: tuple[str, ...] = (),
) -> tuple[subprocess.CompletedProcess[str], Path, Path]:
    workspace = _stage_workspace(tmp_path)
    bin_dir = tmp_path / "bin"
    gopath_dir = tmp_path / "gopath"
    sdk_dir = tmp_path / "android-sdk"
    ndk_dir = sdk_dir / "ndk" / "26.3.11579264"
    runner_temp = tmp_path / "runner-temp"
    call_log = tmp_path / "gomobile-args.json"
    for directory in (bin_dir, gopath_dir, ndk_dir, runner_temp):
        directory.mkdir(parents=True)

    _write_stub_go(bin_dir, gopath_dir, call_log, omit_abis=omit_abis)
    env = {
        "PATH": f"{bin_dir}:/usr/bin:/bin",
        "HOME": str(tmp_path),
        "ANDROID_HOME": str(sdk_dir),
        "RUNNER_TEMP": str(runner_temp),
    }
    if targets is not None:
        env["ZIPPIE_ANDROID_TARGETS"] = targets

    result = subprocess.run(
        ["bash", str(workspace / "companion-android" / "scripts" / "bind-datapath-aar.sh")],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    aar_path = workspace / "companion-android" / "app" / "libs" / "zippie.aar"
    return result, call_log, aar_path


def test_default_targets_bind_arm64_and_arm(tmp_path: Path) -> None:
    result, call_log, aar_path = _run_bind(tmp_path, targets=None)
    assert result.returncode == 0, result.stdout + result.stderr
    assert call_log.is_file()
    import json

    args = json.loads(call_log.read_text(encoding="utf-8"))
    assert args == [
        "bind",
        "-target=android/arm64,android/arm",
        "-androidapi",
        "29",
        "-o",
        str(aar_path),
        "github.com/quadseven/zippie-datapath/mobile",
    ]


@pytest.mark.parametrize(
    ("targets", "missing_abi"),
    [
        (None, "armeabi-v7a"),
        ("android/amd64", "x86_64"),
        ("android", "x86"),
    ],
)
def test_missing_expected_abi_in_aar_fails(
    tmp_path: Path,
    targets: str | None,
    missing_abi: str,
) -> None:
    result, _, _ = _run_bind(tmp_path, targets=targets, omit_abis=(missing_abi,))
    assert result.returncode != 0
    assert f"::error::aar missing jni/{missing_abi}/libgojni.so" in result.stdout


@pytest.mark.parametrize(
    "targets",
    [
        "android/amd64",
        "android/386,android/arm64",
        "android",
    ],
)
def test_custom_targets_override_passes_target_and_verifies_aar(
    tmp_path: Path,
    targets: str,
) -> None:
    result, call_log, _ = _run_bind(tmp_path, targets=targets)
    assert result.returncode == 0, result.stdout + result.stderr
    import json

    args = json.loads(call_log.read_text(encoding="utf-8"))
    assert f"-target={targets}" in args


@pytest.mark.parametrize(
    "bad_targets",
    [
        "",
        "   ",
        ",android/arm64",
        "android/arm64,",
        "android/arm64,,android/arm",
        "android/arm64, android/arm",
        "android/mips",
        "ios",
        "android/arm64,ios",
    ],
)
def test_invalid_targets_rejected_before_invoking_gomobile(
    tmp_path: Path,
    bad_targets: str,
) -> None:
    result, call_log, _ = _run_bind(tmp_path, targets=bad_targets)
    assert result.returncode != 0
    assert "::error::" in result.stdout
    assert not call_log.exists(), "gomobile should not be invoked on invalid targets"


def test_gradle_abi_filters_match_gomobile_target_mapping() -> None:
    text = GRADLE_FILE.read_text(encoding="utf-8")
    expected_snippets = (
        'providers.environmentVariable("ZIPPIE_ANDROID_TARGETS").orNull ?: "android/arm64,android/arm"',
        '"android" -> abis.addAll(listOf("arm64-v8a", "armeabi-v7a", "x86", "x86_64"))',
        '"android/arm64" -> abis.add("arm64-v8a")',
        '"android/arm" -> abis.add("armeabi-v7a")',
        '"android/386" -> abis.add("x86")',
        '"android/amd64" -> abis.add("x86_64")',
        "abiFilters.addAll(zippieAndroidAbiFilters)",
        "throw GradleException(",
    )
    for snippet in expected_snippets:
        assert snippet in text, f"missing expected Gradle ABI mapping snippet: {snippet}"
