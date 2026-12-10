"""The deploy must work on a router flashed from stock OpenWrt (docs/rebuild-from-clean-openwrt.md).

Every assertion here is a failure the stock-OpenWrt proof actually hit
(`scripts/openwrt-vm-proof.sh`, docs/rebuild-from-clean-openwrt.md). The proof is
the real test; these pin each fix so a refactor cannot quietly take it out.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
DEPLOY = ROOT / "scripts" / "deploy-openwrt.sh"
FIRST_BOOT = ROOT / "scripts" / "openwrt-first-boot.sh"
IMAGE = ROOT / "scripts" / "openwrt-image.sh"
PACKAGES = ROOT / "travel" / "gl-mt3000" / "packages.list"


@pytest.fixture(scope="module")
def deploy() -> str:
    return DEPLOY.read_text()


def _packages() -> list[str]:
    return [
        ln.strip()
        for ln in PACKAGES.read_text().splitlines()
        if ln.strip() and not ln.lstrip().startswith("#")
    ]


@pytest.mark.parametrize("script", [DEPLOY, FIRST_BOOT, IMAGE])
def test_scripts_parse(script: Path) -> None:
    subprocess.run(["bash", "-n", str(script)], check=True)


def test_one_package_list_feeds_both_scripts(deploy: str) -> None:
    """Two lists is how a rebuilt router ends up missing a package."""
    assert "travel/gl-mt3000/packages.list" in deploy
    assert "travel/gl-mt3000/packages.list" in FIRST_BOOT.read_text()
    assert "python3-pynacl curl tailscale}" not in deploy


@pytest.mark.parametrize(
    "pkg",
    [
        "python3-light",
        "python3-openssl",  # stock python has no _ssl without it
        "python3-codecs",  # the dashboard dies on 'unknown encoding: idna'
        "python3-pynacl",
        "tailscale",
        "wireguard-tools",
        "kmod-wireguard",
        "ip-full",
        "iwinfo",
        "nextdns",
        "sqm-scripts",
        "kmod-sched-cake",
    ],
)
def test_the_package_the_agent_needs_is_listed(pkg: str) -> None:
    assert pkg in _packages()


def test_python_is_checked_before_the_rollback_is_armed(deploy: str) -> None:
    check = deploy.index('command -v python3 >/dev/null"')
    arm = deploy.index('say "arming the rollback"')
    assert check < arm


def test_boot_service_is_installed_before_the_restart(deploy: str) -> None:
    """A first restart has nothing to start if the init script comes after it."""
    init = deploy.index('cat > /etc/init.d/zippie && chmod +x /etc/init.d/zippie"')
    restart = deploy.index('say "restarting agent')
    assert init < restart


def test_first_install_skips_only_the_agent_came_back_check(deploy: str) -> None:
    assert "first install: there is no agent on this router to restore" in deploy
    # The other pre-test proofs are not conditional on there being an agent.
    for proof in ("self-disarmed", "the rollback fired but put nothing in logread"):
        assert proof in deploy


def test_identity_file_is_a_flag_not_a_default(deploy: str) -> None:
    assert "--identity)" in deploy
    assert 'cp "${IDENTITY_FILE}" "${LIVE_CONFIG}"' in deploy


def test_checksum_helpers_run_the_tool_before_trusting_it(deploy: str) -> None:
    """`command -v` found an md5sum built for another CPU and then it failed."""
    assert "md5sum /dev/null >/dev/null 2>&1" in deploy
    assert "command -v md5sum" not in deploy


def test_a_leg_naming_a_missing_interface_is_warned_about(deploy: str) -> None:
    assert "which this router does not have" in deploy


def test_first_boot_never_takes_a_secret_on_the_command_line() -> None:
    body = FIRST_BOOT.read_text()
    assert "--auth-key=file:" in body
    assert "--auth-key=${TS_AUTHKEY}" not in body
    assert "--auth-key=$TS_AUTHKEY" not in body


def test_first_boot_arms_a_lock_guard_before_it_turns_passwords_off() -> None:
    """With a blank root password ssh's "none" auth succeeds, so a key cannot be
    proven until password login is off. The guard is what makes that safe."""
    body = FIRST_BOOT.read_text()
    guard = body.index("lock guard armed")
    off = body.index("dropbear.main.PasswordAuth=off && uci set")
    removed = body.index('grep -v ${GUARD_TAG} | crontab -" ||')
    assert guard < off < removed
    assert "a connection with no key still gets in" in body


def test_the_image_script_pins_a_hash_and_checks_upstream() -> None:
    body = IMAGE.read_text()
    assert "243aca6136dad4d56915d47fbf8eff344588389639cc7421fccde90ddb7286cb" in body
    assert "sha256sums" in body
    assert "was deleted" in body
