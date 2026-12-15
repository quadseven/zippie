"""Verify Android Gradle parallelism, configuration cache, and parallel unit test settings."""

from __future__ import annotations

import re
from pathlib import Path

REPO = Path(__file__).resolve().parents[3]
GRADLE_PROPERTIES = REPO / "companion-android" / "gradle.properties"
APP_BUILD_GRADLE = REPO / "companion-android" / "app" / "build.gradle.kts"
BUILD_SIGNED_APK = REPO / "companion-android" / "ci" / "build-signed-apk.sh"


def _parse_properties(path: Path) -> dict[str, str]:
    props: dict[str, str] = {}
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        props[key.strip()] = value.strip()
    return props


def test_gradle_properties_enables_parallel_and_configuration_cache() -> None:
    props = _parse_properties(GRADLE_PROPERTIES)
    assert props.get("android.useAndroidX") == "true"
    assert props.get("org.gradle.jvmargs") == "-Xmx2048m -Dfile.encoding=UTF-8"
    assert props.get("org.gradle.parallel") == "true"
    assert props.get("org.gradle.caching") == "true"
    assert props.get("org.gradle.configuration-cache") == "true"


def test_app_build_gradle_uses_providers_environment_variable_not_system_getenv() -> None:
    text = APP_BUILD_GRADLE.read_text(encoding="utf-8")
    assert "System.getenv" not in text, (
        "direct System.getenv calls break Gradle configuration cache input tracking"
    )
    expected_calls = (
        "providers.environmentVariable(name).orNull",
        'providers.environmentVariable("ZIPPIE_VERSION_CODE").orNull',
        'providers.environmentVariable("ZIPPIE_VERSION_LABEL").orNull',
        'providers.environmentVariable("ZIPPIE_KEYSTORE_PATH").orNull',
        'providers.environmentVariable("ZIPPIE_ANDROID_TARGETS").orNull',
    )
    for snippet in expected_calls:
        assert snippet in text, f"missing configuration-cache-safe env lookup: {snippet}"


def test_release_signing_guard_captures_boolean_outside_do_first() -> None:
    text = APP_BUILD_GRADLE.read_text(encoding="utf-8")
    match = re.search(
        r'tasks\.matching\s*\{\s*it\.name\s*==\s*"packageRelease"\s*\|\|\s*it\.name\s*==\s*"bundleRelease"\s*\}\.configureEach\s*\{(.*?)\n\}',
        text,
        re.DOTALL,
    )
    assert match is not None, "could not locate packageRelease/bundleRelease guard block"
    guard_block = match.group(1)
    assert "doFirst {" in guard_block
    before_do_first, inside_do_first = guard_block.split("doFirst {", 1)
    assert "val hasSigningKey = zippieKeystoreFile != null" in before_do_first
    assert "if (!hasSigningKey)" in inside_do_first
    assert "zippieKeystoreFile" not in inside_do_first


def test_unit_tests_configure_max_parallel_forks() -> None:
    text = APP_BUILD_GRADLE.read_text(encoding="utf-8")
    assert "testOptions {" in text
    assert "unitTests.all {" in text
    assert (
        "it.maxParallelForks = (Runtime.getRuntime().availableProcessors() / 2).coerceAtLeast(1)"
        in text
    )


def test_build_signed_apk_disables_configuration_cache() -> None:
    lines = [
        line.strip()
        for line in BUILD_SIGNED_APK.read_text(encoding="utf-8").splitlines()
        if line.strip().startswith("./gradlew ")
    ]
    assert lines == [
        './gradlew --no-daemon --no-configuration-cache "${GRADLE_TASKS[@]}"',
    ]
    assert all("--no-configuration-cache" in line for line in lines)


def test_app_build_gradle_rejects_signed_build_with_configuration_cache() -> None:
    text = APP_BUILD_GRADLE.read_text(encoding="utf-8")
    guard_idx = text.find("buildFeatures.configurationCache.active.get()")
    signing_idx = text.find("signingConfigs {")
    assert guard_idx != -1, "missing BuildFeatures configuration-cache check for signed builds"
    assert signing_idx != -1, "missing signingConfigs block"
    assert guard_idx < signing_idx, (
        "configuration-cache guard must run before signingConfigs reads signing secrets"
    )
    assert "signed builds must run with --no-configuration-cache" in text
