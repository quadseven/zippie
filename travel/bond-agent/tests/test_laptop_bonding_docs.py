"""Verify laptop-to-router onboarding docs are unified and free of active UTR instructions."""

from __future__ import annotations

from pathlib import Path

REPO = Path(__file__).resolve().parents[3]

ACTIVE_ONBOARDING_DOCS = [
    REPO / "docs" / "hardware.md",
    REPO / "docs" / "setup-reference.md",
    REPO / "docs" / "runbook.md",
    REPO / "travel" / "rpi" / "README.md",
    REPO / "docs" / "architecture.md",
    REPO / "docs" / "tailnet-home.md",
]

RETIRED_UTR_INSTRUCTIONS = [
    "UTR WAN",
    "Join UTR Wi-Fi",
    "LAN toward UniFi UTR",
    "clients join UTR",
    "[ UniFi UTR ]",
    "## Day 0 — UTR",
    "Make eth0 a LAN for the UTR",
    "reach UTR clients",
    "Designed for Pi, GL-MT3000, UniFi UTR",
]


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def test_laptop_bonding_guide_exists_and_covers_end_to_end_flow():
    guide = REPO / "docs" / "laptop-bonding-guide.md"
    assert guide.is_file(), "docs/laptop-bonding-guide.md must exist"
    text = _read(guide)
    required_fragments = [
        "no standalone laptop client binary",
        "install-home.sh",
        "zippie-home init",
        "GL-MT3000",
        "rebuild-from-clean-openwrt.md",
        "uci set wireless",
        "wifi reload",
        "inherit the station's channel",
        "curl https://ifconfig.me",
        "/api/status",
        "zippie status",
    ]
    missing = [frag for frag in required_fragments if frag not in text]
    assert missing == [], f"laptop-bonding-guide.md missing: {missing}"


def test_readme_links_laptop_bonding_guide_and_states_router_model():
    text = _read(REPO / "README.md")
    assert "no standalone laptop binary" in text.lower()
    assert "docs/laptop-bonding-guide.md" in text


def test_setup_reference_states_no_standalone_laptop_client():
    text = _read(REPO / "docs" / "setup-reference.md")
    assert "no standalone laptop client" in text.lower()
    assert "laptop-bonding-guide.md" in text


def test_openwrt_rebuild_and_mt3000_guides_cover_ap_and_laptop_verification():
    rebuild_text = _read(REPO / "docs" / "rebuild-from-clean-openwrt.md")
    assert "Wi-Fi radios disabled" in rebuild_text
    assert "uci set wireless" in rebuild_text
    assert "inherits the station's" in rebuild_text
    assert "curl https://ifconfig.me" in rebuild_text
    assert "laptop-bonding-guide.md" in rebuild_text

    mt3000_text = _read(REPO / "travel" / "gl-mt3000" / "README.md")
    assert "curl https://ifconfig.me" in mt3000_text
    assert "zippie status" in mt3000_text
    assert "/api/status" in mt3000_text
    assert "laptop-bonding-guide.md" in mt3000_text


def test_active_onboarding_docs_do_not_route_laptops_through_retired_utr():
    violations = []
    for path in ACTIVE_ONBOARDING_DOCS:
        text = _read(path)
        for pattern in RETIRED_UTR_INSTRUCTIONS:
            if pattern in text:
                violations.append(f"{path.relative_to(REPO)}: {pattern!r}")
    assert violations == [], f"active UTR instructions remain: {violations}"


def test_unifi_utr_readme_is_marked_retired():
    text = _read(REPO / "travel" / "unifi-utr" / "README.md")
    assert "Retired" in text
    assert "laptop-bonding-guide.md" in text


def test_laptop_guide_covers_packet_mode_bare_host_and_radio_country():
    text = _read(REPO / "docs" / "laptop-bonding-guide.md")
    assert "--transport-port 51831" in text
    assert "zippie-home-transport" in text
    assert "--profile gl-mt3000" in text
    assert "home_port = 51820" in text
    r0 = text.index("wireless.radio0.country")
    r1 = text.index("wireless.radio1.country")
    commit = text.index("uci commit wireless")
    assert r0 < commit and r1 < commit


def test_rebuild_doc_sets_radio_country_before_commit():
    text = _read(REPO / "docs" / "rebuild-from-clean-openwrt.md")
    r0 = text.index("wireless.radio0.country")
    r1 = text.index("wireless.radio1.country")
    commit = text.index("uci commit wireless")
    assert r0 < commit and r1 < commit


def test_rpi_readme_imports_and_starts_before_verification():
    text = _read(REPO / "travel" / "rpi" / "README.md")
    import_pos = text.index("## Import client + start")
    verify_pos = text.index("curl https://ifconfig.me")
    assert import_pos < verify_pos
