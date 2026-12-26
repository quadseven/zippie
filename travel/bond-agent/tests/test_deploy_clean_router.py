"""The deploy must work on a router flashed from stock OpenWrt (docs/rebuild-from-clean-openwrt.md).

Every assertion here is a failure the stock-OpenWrt proof actually hit
(`scripts/openwrt-vm-proof.sh`, docs/rebuild-from-clean-openwrt.md). The proof is
the real test; these pin each fix so a refactor cannot quietly take it out.
"""

from __future__ import annotations

import json
import os
import re
import stat
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
DEPLOY = ROOT / "scripts" / "deploy-openwrt.sh"
FIRST_BOOT = ROOT / "scripts" / "openwrt-first-boot.sh"
IMAGE = ROOT / "scripts" / "openwrt-image.sh"
PACKAGES = ROOT / "travel" / "gl-mt3000" / "packages.list"
REBUILD_DOC = ROOT / "docs" / "rebuild-from-clean-openwrt.md"
MT3000_README = ROOT / "travel" / "gl-mt3000" / "README.md"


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


def _sh_code_blocks(markdown: str) -> list[str]:
    return re.findall(r"```(?:sh|bash)\n(.*?)```", markdown, flags=re.DOTALL)


def _markdown_section(markdown: str, heading: str) -> str:
    start = markdown.index(heading)
    level = heading.split(" ", 1)[0]
    rest = markdown[start + len(heading) :]
    m = re.search(rf"^#{{1,{len(level)}}} ", rest, flags=re.MULTILINE)
    return rest[: m.start()] if m else rest


def test_rebuild_doc_schedules_restart_via_cron_not_inline_ssh() -> None:
    body = REBUILD_DOC.read_text()
    step5 = _markdown_section(body, "### 5. Restart onto the keys and check")
    blocks = _sh_code_blocks(body)
    for block in blocks:
        for line in block.splitlines():
            assert not re.match(r"^\s*ssh\s+\S+\s+/etc/zippie/restart-once\.sh\s*$", line)
    assert "crontab -l" in step5
    assert "/etc/zippie/restart-once.sh" in step5
    assert "/etc/init.d/cron reload" in step5
    assert "grep restart-once" in step5


def test_rebuild_doc_documents_stock_openwrt_wifi_sta_setup() -> None:
    body = REBUILD_DOC.read_text()
    assert "network.wwan" in body
    assert "mode='sta'" in body or "mode=sta" in body
    assert "ip -br link" in body
    assert "iwinfo" in body
    assert "apclix0" in body and "apcli0" in body


def test_mt3000_readme_uses_pinned_runtime_instead_of_eol_python39() -> None:
    body = MT3000_README.read_text()
    runtime_blocks = [b for b in _sh_code_blocks(body) if "scripts/install-runtime.sh" in b]
    assert runtime_blocks
    assert "travel/gl-mt3000/packages.list" in body
    assert "opkg install python3-light" not in body
    assert "uv pip install --target" not in body


def _write_vendor_ssh_stub(tmp_path: Path) -> tuple[Path, Path, Path]:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    argv_log = tmp_path / "ssh_argv.log"
    stdin_capture = tmp_path / "ssh_stdin.json"
    stub = bin_dir / "ssh"
    stub.write_text(
        "#!/usr/bin/env bash\n"
        f'printf "%s\\n" "$*" >> "{argv_log}"\n'
        'cmd="${@: -1}"\n'
        'case "$cmd" in\n'
        '  *DISTRIB_RELEASE*) echo "${STUB_RELEASE:-21.02-SNAPSHOT}" ;;\n'
        '  *DISTRIB_ARCH*) echo "aarch64_cortex-a53" ;;\n'
        '  *"uci set nextdns.main.config="*) cat > "${0%/*}/profile" ;;\n'
        '  *"uci -q get nextdns.main.config"*) cat "${0%/*}/profile" ;;\n'
        '  *"[ -x /usr/bin/zippie ]"*) exit 0 ;;\n'
        '  *"zippie import"*) cat > "' + str(stdin_capture) + '" ;;\n'
        '  *"keys.json"*) echo "  keys for: ethernet, hotspot" ;;\n'
        '  *"/etc/zippie/env"*) target=/etc/zippie/env\n'
        '    cd "${0%/*}" || exit 1\n'
        '    exec sh -c "${cmd//$target/./env}" ;;\n'
        "  *) exit 0 ;;\n"
        "esac\n"
    )
    stub.chmod(stub.stat().st_mode | stat.S_IXUSR)
    return bin_dir, argv_log, stdin_capture


ENV_BASE = "https://example.com/refresh"
ENV_TELEMETRY = {
    "DD_API_KEY": "example_" * 3,
    "DD_SITE": "example.com",
    "ZIPPIE_TAGS": "role:router,group:it's $HOME",
}


def _install_router_env(tmp_path: Path, **settings: str) -> dict[str, str]:
    """Run the secrets phase against a stub router; return what its env exports."""
    bin_dir, argv_log, _ = _write_vendor_ssh_stub(tmp_path)
    result = subprocess.run(
        ["bash", str(FIRST_BOOT), "secrets", "192.0.2.1"],
        env={"PATH": f"{bin_dir}:{os.environ['PATH']}", **settings},
        capture_output=True,
        text=True,
        check=True,
    )
    public = argv_log.read_text() + result.stdout + result.stderr
    for value in (ENV_BASE, ENV_TELEMETRY["DD_API_KEY"], ENV_TELEMETRY["ZIPPIE_TAGS"]):
        assert value not in public
    assert stat.S_IMODE((bin_dir / "env").stat().st_mode) == 0o600
    output = subprocess.check_output(["sh", "-c", ". ./env && env"], cwd=bin_dir, env={}, text=True)
    return dict(line.split("=", 1) for line in output.splitlines())


def test_first_boot_requires_a_profile_before_starting_the_tailnet(tmp_path: Path) -> None:
    bin_dir, log, _ = _write_vendor_ssh_stub(tmp_path)
    env = {"PATH": f"{bin_dir}:{os.environ['PATH']}", "STUB_RELEASE": "24.10.1"}
    command = ["bash", str(FIRST_BOOT), "base", "192.0.2.1"]
    missing = subprocess.run(command, env=env, capture_output=True, text=True, timeout=15)
    assert missing.returncode != 0
    assert "NEXTDNS_PROFILE is required" in missing.stderr
    assert "/etc/init.d/tailscale start" not in log.read_text()

    env["NEXTDNS_PROFILE"] = "abc123"
    subprocess.run(command, env=env, capture_output=True, text=True, check=True, timeout=15)
    assert (bin_dir / "profile").read_text() == "abc123\n"
    assert "/etc/init.d/tailscale start" in log.read_text()


def test_first_boot_merges_refresh_and_telemetry(tmp_path: Path) -> None:
    assert _install_router_env(tmp_path, MUSTER_BASE_URL=ENV_BASE)["MUSTER_BASE_URL"] == ENV_BASE
    values = _install_router_env(tmp_path, **ENV_TELEMETRY)
    assert values["MUSTER_BASE_URL"] == ENV_BASE
    assert ENV_TELEMETRY.items() <= values.items()


def test_first_boot_env_update_replaces_only_the_names_it_was_given(tmp_path: Path) -> None:
    _install_router_env(tmp_path, MUSTER_BASE_URL=ENV_BASE, **ENV_TELEMETRY)
    target = next(tmp_path.rglob("env"))
    with target.open("a") as handle:
        handle.write("export KEEP=present\n")
    target.chmod(0o644)
    changed = ENV_BASE + "/new"
    values = _install_router_env(tmp_path, MUSTER_BASE_URL=changed)
    assert values["MUSTER_BASE_URL"] == changed
    assert values["KEEP"] == "present"
    assert ENV_TELEMETRY.items() <= values.items()
    for name in (*ENV_TELEMETRY, "MUSTER_BASE_URL"):
        assert target.read_text().count(f"export {name}=") == 1

    before = target.read_bytes()
    _install_router_env(tmp_path)
    assert target.read_bytes() == before


def test_first_boot_release_gate_allows_vendor_secrets_but_blocks_vendor_base(
    tmp_path: Path,
) -> None:
    bin_dir, argv_log, stdin_capture = _write_vendor_ssh_stub(tmp_path)
    env = {k: v for k, v in os.environ.items() if k != "ZIPPIE_EXPECT_RELEASE"}
    env["PATH"] = f"{bin_dir}:{env.get('PATH', '')}"

    base_res = subprocess.run(
        ["bash", str(FIRST_BOOT), "base", "198.51.100.10"],
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )
    assert base_res.returncode != 0
    assert "release 21.02-SNAPSHOT is not 24.10.x" in (base_res.stdout + base_res.stderr)

    bundle = tmp_path / "client.json"
    secret_payload = {
        "home": {"endpoint": "vpn.realhome.net", "server_public_key": "pub-key"},
        "client": {"paths": [{"name": "ethernet", "private_key": "secret-priv-key-value"}]},
    }
    bundle.write_text(json.dumps(secret_payload))

    secrets_res = subprocess.run(
        ["bash", str(FIRST_BOOT), "secrets", "198.51.100.10", "--client-bundle", str(bundle)],
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )
    assert secrets_res.returncode == 0, secrets_res.stdout + secrets_res.stderr
    assert "secrets are done" in secrets_res.stdout
    assert json.loads(stdin_capture.read_text()) == secret_payload
    assert "secret-priv-key-value" not in argv_log.read_text()


def test_mt3000_readme_documents_identity_flag_for_fresh_routers() -> None:
    body = MT3000_README.read_text()
    deploy_blocks = [b for b in _sh_code_blocks(body) if "scripts/deploy-openwrt.sh" in b]
    assert deploy_blocks
    assert any("--identity" in b for b in deploy_blocks)
    assert "omit\n# --identity" in body or "omit `--identity`" in body


def test_mt3000_readme_avoids_bare_post_deploy_zippie_import() -> None:
    body = MT3000_README.read_text()
    for block in _sh_code_blocks(body):
        for line in block.splitlines():
            if re.match(r"^\s*(?:/usr/bin/)?zippie\s+import\b", line):
                assert "--dest" in line
    assert "scripts/openwrt-first-boot.sh secrets" in body
    assert "keys.json" in body


def test_mt3000_readme_requires_interface_only_matching() -> None:
    body = MT3000_README.read_text()
    section = _markdown_section(body, "## Interface naming")
    assert "interface only" in section.lower()
    assert "Prefer **SSID match**" not in body
    assert "match them by SSID" not in body
