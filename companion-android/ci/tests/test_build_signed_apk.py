"""Verify build-signed-apk.sh combines assembleRelease and bundleRelease into one Gradle run.

When ZIPPIE_BUILD_BUNDLE is enabled, build-signed-apk.sh must invoke
`./gradlew --no-daemon --no-configuration-cache assembleRelease bundleRelease`
exactly once rather than paying for two cold Gradle JVM startups. When
ZIPPIE_BUILD_BUNDLE is 0 or unset, it must invoke only `assembleRelease`,
clean any stale bundle outputs, and skip AAB verification.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import stat
import subprocess
import sys
from pathlib import Path

import pytest

CI_DIR = Path(__file__).resolve().parent.parent
BUILD_SCRIPT = CI_DIR / "build-signed-apk.sh"
APK_FACTS = CI_DIR / "apk-facts.py"

TEST_CERT = b"stub-testkey-certificate"
TEST_CERT_DIGEST = hashlib.sha256(TEST_CERT).hexdigest()

STUB_GRADLEW = f"""#!{sys.executable}
import io
import json
import os
import struct
import sys
import zipfile
from pathlib import Path

PACKAGE = "app.zippie.companion"
CERT = {TEST_CERT!r}


def _u8s(s: str) -> bytes:
    b = s.encode("utf-8")
    return bytes([len(s), len(b)]) + b


def _build_axml(package: str, version_code: int, version_name: str) -> bytes:
    strings = ["manifest", "unused", "package", package, version_name]
    enc = [_u8s(s) for s in strings]
    offsets = []
    off = 0
    for item in enc:
        offsets.append(off)
        off += len(item)
    strings_start = 28 + 4 * len(strings)
    body = struct.pack("<IIIII", len(strings), 0, 1 << 8, strings_start, 0)
    body += struct.pack("<%dI" % len(strings), *offsets)
    body += b"".join(enc)
    pool = struct.pack("<HHI", 0x0001, 28, 8 + len(body)) + body

    resmap_body = struct.pack("<II", 0x0101021B, 0x0101021C)
    resmap = struct.pack("<HHI", 0x0180, 8, 8 + len(resmap_body)) + resmap_body

    def attr(name_idx: int, raw_idx: int, data_type: int, data: int) -> bytes:
        return struct.pack("<IIi", 0, name_idx, raw_idx) + struct.pack(
            "<HBBI", 8, 0, data_type, data
        )

    attrs = b"".join(
        [
            attr(2, 3, 0x03, 0),
            attr(0, -1, 0x10, version_code),
            attr(1, 4, 0x03, 0),
        ]
    )
    node = struct.pack("<IIHHHHHH", 0, 0, 20, 20, 3, 0xFFFF, 0xFFFF, 0xFFFF) + attrs
    element = struct.pack("<HHI", 0x0102, 8, 8 + len(node)) + node
    return (
        struct.pack("<HHI", 0x0003, 8, 8 + len(pool) + len(resmap) + len(element))
        + pool
        + resmap
        + element
    )


def _lp(data: bytes) -> bytes:
    return struct.pack("<I", len(data)) + data


def _add_v2_block(apk: bytes, cert_der: bytes) -> bytes:
    eocd = apk.rfind(b"PK\\x05\\x06")
    cd_offset = struct.unpack_from("<I", apk, eocd + 16)[0]
    signed_data = _lp(b"") + _lp(_lp(cert_der)) + _lp(b"")
    value = _lp(_lp(_lp(signed_data)))
    pair = struct.pack("<Q", 4 + len(value)) + struct.pack("<I", 0x7109871A) + value
    size = len(pair) + 24
    block = (
        struct.pack("<Q", size) + pair + struct.pack("<Q", size) + b"APK Sig Block 42"
    )
    new_eocd = bytearray(apk[eocd:])
    struct.pack_into("<I", new_eocd, 16, cd_offset + len(block))
    return apk[:cd_offset] + block + apk[cd_offset:eocd] + bytes(new_eocd)


def main() -> int:
    args = sys.argv[1:]
    with Path(os.environ["STUB_GRADLEW_LOG"]).open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(args) + "\\n")

    version_code = int(os.environ["ZIPPIE_VERSION_CODE"])
    version_name = "0.1.0-" + os.environ["ZIPPIE_VERSION_LABEL"]

    if "assembleRelease" in args:
        out_dir = Path("app/build/outputs/apk/release")
        out_dir.mkdir(parents=True, exist_ok=True)
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_STORED) as zf:
            zf.writestr(
                "AndroidManifest.xml",
                _build_axml(PACKAGE, version_code, version_name),
            )
        (out_dir / "app-release.apk").write_bytes(_add_v2_block(buf.getvalue(), CERT))

    if "bundleRelease" in args:
        aab_dir = Path("app/build/outputs/bundle/release")
        aab_dir.mkdir(parents=True, exist_ok=True)
        (aab_dir / "app-release.aab").write_bytes(b"stub-aab")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
"""


def _write_executable(path: Path, content: str) -> None:
    path.write_text(content, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR)


def _init_git_repo(repo_dir: Path) -> None:
    subprocess.run(["git", "init", "-q"], cwd=repo_dir, check=True)
    subprocess.run(
        ["git", "config", "user.email", "test@example.com"], cwd=repo_dir, check=True
    )
    subprocess.run(["git", "config", "user.name", "Test"], cwd=repo_dir, check=True)
    (repo_dir / "README.md").write_text("stub\n", encoding="utf-8")
    subprocess.run(["git", "add", "README.md"], cwd=repo_dir, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=repo_dir, check=True)


def _install_stub_sdk(sdk_dir: Path) -> None:
    tools_dir = sdk_dir / "build-tools" / "35.0.0"
    tools_dir.mkdir(parents=True)
    _write_executable(
        tools_dir / "apksigner",
        "#!/bin/sh\n"
        "echo 'Verifies'\n"
        "echo 'Verified using v2 scheme (APK Signature Scheme v2): true'\n"
        f"echo 'V2 Signer: certificate SHA-256 digest: {TEST_CERT_DIGEST}'\n",
    )
    _write_executable(
        tools_dir / "aapt2",
        "#!/bin/sh\n"
        "printf \"package: name='app.zippie.companion' "
        "versionCode='%s' versionName='0.1.0-%s'\\n\" "
        '"$ZIPPIE_VERSION_CODE" "$ZIPPIE_VERSION_LABEL"\n',
    )
    _write_executable(tools_dir / "zipalign", "#!/bin/sh\nexit 0\n")


def _install_stub_jarsigner(bin_dir: Path) -> None:
    bin_dir.mkdir(parents=True, exist_ok=True)
    _write_executable(
        bin_dir / "jarsigner",
        "#!/bin/sh\nprintf '%s\\n' \"$*\" >> \"$STUB_JARSIGNER_LOG\"\necho 'jar verified.'\n",
    )


def _setup_workspace(tmp_path: Path) -> dict[str, Path]:
    repo_dir = tmp_path / "repo"
    project_dir = repo_dir / "companion-android"
    ci_dir = project_dir / "ci"
    ci_dir.mkdir(parents=True)
    _init_git_repo(repo_dir)

    shutil.copy2(BUILD_SCRIPT, ci_dir / "build-signed-apk.sh")
    shutil.copy2(APK_FACTS, ci_dir / "apk-facts.py")
    _write_executable(project_dir / "gradlew", STUB_GRADLEW)

    sdk_dir = tmp_path / "android-sdk"
    _install_stub_sdk(sdk_dir)

    bin_dir = tmp_path / "bin"
    _install_stub_jarsigner(bin_dir)

    return {
        "project_dir": project_dir,
        "script": ci_dir / "build-signed-apk.sh",
        "sdk_dir": sdk_dir,
        "bin_dir": bin_dir,
        "gradlew_log": tmp_path / "gradlew.log",
        "jarsigner_log": tmp_path / "jarsigner.log",
        "output": tmp_path / "github-output",
    }


def _run_build_script(
    ws: dict[str, Path], bundle_env: str | None
) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    env.pop("ZIPPIE_BUILD_BUNDLE", None)
    env.pop("ZIPPIE_VERSION_CODE", None)
    env.pop("GITHUB_STEP_SUMMARY", None)
    env["GITHUB_OUTPUT"] = str(ws["output"])
    env.update(
        {
            "PATH": str(ws["bin_dir"]) + os.pathsep + env["PATH"],
            "ANDROID_HOME": str(ws["sdk_dir"]),
            "ZIPPIE_KEYSTORE_PATH": str(ws["project_dir"].parent / "stub.jks"),
            "ZIPPIE_KEYSTORE_PASSWORD": "stub-value",
            "ZIPPIE_KEY_ALIAS": "throwaway",
            "ZIPPIE_KEY_PASSWORD": "stub-value",
            "ZIPPIE_BUILD_MARKER": "TESTKEY",
            "STUB_GRADLEW_LOG": str(ws["gradlew_log"]),
            "STUB_JARSIGNER_LOG": str(ws["jarsigner_log"]),
        }
    )
    if bundle_env is not None:
        env["ZIPPIE_BUILD_BUNDLE"] = bundle_env

    return subprocess.run(
        [str(ws["script"])],
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )


def _read_gradlew_calls(log_path: Path) -> list[list[str]]:
    if not log_path.exists():
        return []
    return [
        json.loads(line)
        for line in log_path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


def test_bundle_enabled_invokes_gradlew_once_with_both_tasks(tmp_path: Path) -> None:
    ws = _setup_workspace(tmp_path)
    result = _run_build_script(ws, bundle_env="1")
    assert result.returncode == 0, result.stderr

    assert _read_gradlew_calls(ws["gradlew_log"]) == [
        [
            "--no-daemon",
            "--no-configuration-cache",
            "assembleRelease",
            "bundleRelease",
        ],
    ]
    dist_files = sorted(
        p.suffix for p in (ws["project_dir"] / "app/build/dist").iterdir()
    )
    assert dist_files == [".aab", ".apk"]
    assert len(ws["jarsigner_log"].read_text(encoding="utf-8").splitlines()) == 1


def test_the_digest_of_the_shipped_file_is_printed_and_handed_on(
    tmp_path: Path,
) -> None:
    ws = _setup_workspace(tmp_path)
    result = _run_build_script(ws, bundle_env=None)
    assert result.returncode == 0, result.stderr
    (apk,) = (ws["project_dir"] / "app/build/dist").glob("*.apk")
    # Oracle: the system's own tool on the shipped file, not the hash the script uses.
    tool = shutil.which("sha256sum") or shutil.which("shasum")
    assert tool, "no system SHA-256 tool"
    flags = ["-a", "256"] if tool.endswith("shasum") else []
    listed = subprocess.run(
        [tool, *flags, str(apk)], capture_output=True, text=True, check=True
    )
    digest = listed.stdout.split()[0]
    assert len(digest) == 64
    assert f"  file        SHA-256 {digest}" in result.stdout.splitlines()
    assert ws["output"].read_text(encoding="utf-8") == f"sha256={digest}\n"


@pytest.mark.parametrize("bundle_env", ["0", None])
def test_bundle_disabled_or_unset_invokes_assemble_only(
    tmp_path: Path, bundle_env: str | None
) -> None:
    ws = _setup_workspace(tmp_path)
    stale_aab = ws["project_dir"] / "app/build/outputs/bundle/release/stale.aab"
    stale_aab.parent.mkdir(parents=True)
    stale_aab.write_bytes(b"stale")

    result = _run_build_script(ws, bundle_env=bundle_env)
    assert result.returncode == 0, result.stderr

    assert _read_gradlew_calls(ws["gradlew_log"]) == [
        [
            "--no-daemon",
            "--no-configuration-cache",
            "assembleRelease",
        ],
    ]
    assert not stale_aab.exists(), "stale AAB output must be cleaned before Gradle runs"
    dist_files = sorted(
        p.suffix for p in (ws["project_dir"] / "app/build/dist").iterdir()
    )
    assert dist_files == [".apk"]
    assert not ws["jarsigner_log"].exists(), (
        "jarsigner must not run when bundle is disabled"
    )
