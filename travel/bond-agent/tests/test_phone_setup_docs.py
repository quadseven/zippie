"""Verify phone setup docs, mTLS guide, pairing terminology, and client mode status."""

from __future__ import annotations

from pathlib import Path

REPO = Path(__file__).resolve().parents[3]


def _read(relative_path: str) -> str:
    return (REPO / relative_path).read_text(encoding="utf-8")


def _missing(text: str, required: tuple[str, ...]) -> list[str]:
    return [item for item in required if item not in text]


def test_phone_setup_guide_covers_end_to_end_contributor_flow():
    guide = REPO / "docs" / "phone-setup.md"
    assert guide.is_file(), "docs/phone-setup.md must exist"
    text = guide.read_text(encoding="utf-8")
    required = (
        "dashboard_host",
        "[agent]",
        "127.0.0.1",
        "bind `0.0.0.0`",
        "<state_dir>/console_token",
        "/etc/zippie/state/console_token",
        "/var/lib/zippie/console_token",
        "companion/README.md",
        "companion-android/README.md",
        "stethoscope",
        "BondScreen.swift",
        "DiagnosticsScreen.swift",
        "Store token",
        "Router console",
        "Relay",
        "Endpoint settings",
        "This phone",
        "/api/status",
        "architecture.md#router-console-device-authorization",
        "console token pairing",
        "PairingClient.swift",
    )
    assert _missing(text, required) == []
    assert "**Diagnostics** tab" not in text
    assert "iOS TestFlight" not in text


def test_ios_readme_points_to_diagnostics_stethoscope_not_missing_tab():
    text = _read("companion/README.md")
    assert "**Diagnostics** tab" not in text
    assert "stethoscope" in text
    assert "**Status** tab" in text
    assert "Router console" in text


def test_example_config_explains_lan_bind_and_warns_against_all_interfaces():
    text = _read("configs/examples/zippie.toml")
    required = (
        'dashboard_host = "127.0.0.1"',
        "LAN bridge IP",
        "<router-lan-ip>",
        "docs/phone-setup.md",
        "do not set 0.0.0.0",
    )
    assert _missing(text, required) == []


def test_architecture_mtls_section_has_runnable_openssl_commands_and_boundaries():
    text = _read("docs/architecture.md")
    required = (
        "openssl req -x509 -newkey ec -pkeyopt ec_paramgen_curve:prime256v1",
        "basicConstraints=critical,CA:TRUE",
        "extendedKeyUsage=serverAuth",
        "subjectAltName=IP:${ROUTER_LAN_IP}",
        "extendedKeyUsage=clientAuth",
        "openssl x509 -in phone.crt -outform DER | openssl dgst -sha256",
        "HTTP 200",
        "HTTP 403",
        "Current mobile app support boundaries",
        "docs/phone-setup.md",
    )
    assert _missing(text, required) == []


def test_entry_docs_link_directly_to_phone_setup_guide():
    assert "docs/phone-setup.md" in _read("README.md")
    assert "../docs/phone-setup.md" in _read("companion/PRODUCT.md")
    assert "../docs/phone-setup.md" in _read("companion-android/README.md")


def test_pairing_and_enrollment_terminology_is_disambiguated():
    required = (
        "console token pairing",
        "client home enrollment",
        "PairingClient.swift",
        "companion-android",
    )
    for rel_path in (
        "CONTEXT.md",
        "ARCHITECTURE.md",
        "docs/adr/0022-zippie-companion-client-mode.md",
    ):
        text = _read(rel_path)
        assert _missing(text, required) == [], f"{rel_path} missing terminology"


def test_context_md_does_not_define_bare_pairing_noun():
    text = _read("CONTEXT.md")
    assert "**pairing** -" not in text
    assert "**console token pairing** -" in text
    assert "**client home enrollment** -" in text


def test_standalone_client_mode_is_not_called_proven():
    # Built on Android (#139), carried by no phone yet.
    required = (
        "not proven on any phone yet",
        "#138",
        "#139",
        "ios-client-mode.md",
        "ZippieVpnService.kt",
        "README.md",
    )
    for rel_path in (
        "companion/PRODUCT.md",
        "companion-android/README.md",
        "docs/adr/0022-zippie-companion-client-mode.md",
    ):
        text = " ".join(_read(rel_path).replace("\n>", "\n").split())
        assert _missing(text, required) == [], f"{rel_path} missing client status markers"
