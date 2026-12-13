"""Verify secondary setup docs match CLI flags, init scripts, and README facts."""

from __future__ import annotations

from pathlib import Path

from zippie.cli import build_parser

REPO = Path(__file__).resolve().parents[3]


def _read(relative_path: str) -> str:
    return (REPO / relative_path).read_text(encoding="utf-8")


def _missing(text: str, required: tuple[str, ...]) -> list[str]:
    return [item for item in required if item not in text]


def _present(text: str, forbidden: tuple[str, ...]) -> list[str]:
    return [item for item in forbidden if item in text]


def test_bond_agent_readme_dry_run_command_matches_cli_parser():
    text = _read("travel/bond-agent/README.md")
    expected_cmd = "ZIPPIE_DRY_RUN=1 zippie -c ../../configs/examples/zippie.toml once"
    assert expected_cmd in text
    assert "zippie once -c" not in text

    args = build_parser().parse_args(["-c", "../../configs/examples/zippie.toml", "once"])
    assert args.config == "../../configs/examples/zippie.toml"
    assert args.cmd == "once"


def test_rpi_readme_uses_https_clone_and_sudoedit():
    text = _read("travel/rpi/README.md")
    required = (
        "git clone https://github.com/quadseven/zippie.git",
        "sudoedit /etc/zippie/zippie.toml",
        "sudoedit /etc/zippie/wifi-secrets.json",
    )
    forbidden = (
        "git@github.com:",
        "sudoeditor",
    )
    assert _missing(text, required) == []
    assert _present(text, forbidden) == []


def test_runbook_uses_https_clone_wg_show_boot_safe_mode_and_background_stop():
    text = _read("docs/runbook.md")
    required = (
        "git clone https://github.com/quadseven/zippie.git",
        "wg show",
        "scripts/deploy-openwrt.sh",
        "enables `zippie` at boot",
        "/etc/zippie/safe-mode",
        "(/etc/init.d/zippie stop) >/dev/null 2>&1 &",
        "zippie.init",
    )
    forbidden = (
        "git@github.com:",
        "nc -vzu",
        "not enabled at boot",
        "zippie down; /etc/init.d/zippie stop",
    )
    assert _missing(text, required) == []
    assert _present(text, forbidden) == []


def test_runbook_separates_openwrt_and_rpi_tooling():
    text = _read("docs/runbook.md")
    required = (
        "## Day 0 — travel router (OpenWrt / GL-MT3000, primary)",
        "## Day 0 — travel Pi (Raspberry Pi, optional)",
        "### OpenWrt (GL-MT3000)",
        "### Raspberry Pi and home server (systemd)",
        "iwinfo",
        "logread",
        "scp",
        "systemctl",
        "nmcli",
        "journalctl",
    )
    assert _missing(text, required) == []


def test_setup_reference_documents_loopback_dashboard_key_paths_and_hardware():
    text = _read("docs/setup-reference.md")
    required = (
        "Last checked against the code: 2026-12-13.",
        "http://127.0.0.1:8787/",
        "phone-setup.md",
        "/etc/zippie/keys.json",
        "/var/lib/zippie-home",
        "GL-MT3000",
        "Raspberry Pi 4/5",
        "retired",
    )
    forbidden = (
        "not rechecked",
        "http://<router-tailnet-ip>:8787/",
        "Keys live in `/var/lib/zippie/`",
    )
    assert _missing(text, required) == []
    assert _present(text, forbidden) == []
