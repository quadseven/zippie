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
    bin_dir.mkdir()
    argv_log = tmp_path / "ssh_argv.log"
    stdin_capture = tmp_path / "ssh_stdin.json"
    stub = bin_dir / "ssh"
    stub.write_text(
        "#!/usr/bin/env bash\n"
        f'printf "%s\\n" "$*" >> "{argv_log}"\n'
        'cmd="${@: -1}"\n'
        'case "$cmd" in\n'
        '  *DISTRIB_RELEASE*) echo "21.02-SNAPSHOT" ;;\n'
        '  *DISTRIB_ARCH*) echo "aarch64_cortex-a53" ;;\n'
        '  *"[ -x /usr/bin/zippie ]"*) exit 0 ;;\n'
        '  *"zippie import"*) cat > "' + str(stdin_capture) + '" ;;\n'
        '  *"keys.json"*) echo "  keys for: ethernet, hotspot" ;;\n'
        "  *) exit 0 ;;\n"
        "esac\n"
    )
    stub.chmod(stub.stat().st_mode | stat.S_IXUSR)
    return bin_dir, argv_log, stdin_capture


def test_first_boot_without_a_resolver_profile_never_reaches_the_router(tmp_path: Path) -> None:
    bin_dir, argv_log, _ = _write_vendor_ssh_stub(tmp_path)
    key = tmp_path / "key.pub"
    key.write_text("ssh-ed25519 AAAA fixture\n")
    env = {k: v for k, v in os.environ.items() if k != "NEXTDNS_PROFILE"}
    env["PATH"] = f"{bin_dir}:{env.get('PATH', '')}"

    out = subprocess.run(
        ["bash", str(FIRST_BOOT), "base", "198.51.100.10", "--authorized-key", str(key)],
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )

    assert out.returncode == 1
    assert "NEXTDNS_PROFILE is required" in out.stderr
    assert not argv_log.exists()


def test_first_boot_release_gate_allows_vendor_secrets_but_blocks_vendor_base(
    tmp_path: Path,
) -> None:
    bin_dir, argv_log, stdin_capture = _write_vendor_ssh_stub(tmp_path)
    env = {k: v for k, v in os.environ.items() if k != "ZIPPIE_EXPECT_RELEASE"}
    env["PATH"] = f"{bin_dir}:{env.get('PATH', '')}"
    env["NEXTDNS_PROFILE"] = "fixture"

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


def _write_env_merge_ssh_stub(tmp_path: Path) -> tuple[Path, Path, Path]:
    """An ssh stub that runs the env merge for real against a fake env file.

    The merge command is recognized by its own code - the owned key names it
    rewrites are in it whatever the values are - the fake env file replaces
    /etc/zippie/env in the command text, and the values the script piped
    through ssh's stdin are fed back to the command, so the test exercises
    the exact remote logic a router would run."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    argv_log = tmp_path / "ssh_argv.log"
    values = tmp_path / "values.stdin"
    script = tmp_path / "remote.sh"
    fake_env = tmp_path / "etc" / "zippie" / "env"
    fake_env.parent.mkdir(parents=True)
    fake_env.write_text(
        "# written by hand\n"
        "export DD_API_KEY=oldtelemetrykey\n"
        "export ZIPPIE_TAGS=stale\n"
        "export SOMETHING_ELSE=keepme\n"
    )
    stub = bin_dir / "ssh"
    stub.write_text(
        "#!/usr/bin/env bash\n"
        f'printf "%s\\n" "$*" >> "{argv_log}"\n'
        'cmd="${@: -1}"\n'
        'case "$cmd" in\n'
        '  *DISTRIB_RELEASE*) echo "21.02-SNAPSHOT" ;;\n'
        '  *DISTRIB_ARCH*) echo "aarch64_cortex-a53" ;;\n'
        '  *"[ -x /usr/bin/zippie ]"*) exit 0 ;;\n'
        '  *"export ZIPPIE_TAGS=%s"*)\n'
        f'    cat > "{values}"\n'
        f'    sed "s#/etc/zippie/env#{fake_env}#g" <<<"$cmd" > "{script}"\n'
        f'    bash "{script}" < "{values}"\n'
        "    ;;\n"
        '  *grep*|*"ls -l"*)\n'
        f'    sed "s#/etc/zippie/env#{fake_env}#g" <<<"$cmd" | bash\n'
        "    ;;\n"
        "  *) exit 0 ;;\n"
        "esac\n"
    )
    stub.chmod(stub.stat().st_mode | stat.S_IXUSR)
    return bin_dir, argv_log, fake_env


def _run_secrets_with_env(bin_dir: Path, overrides: dict[str, str]):
    env = dict(os.environ)
    env["PATH"] = f"{bin_dir}:{env.get('PATH', '')}"
    for name in ("DD_API_KEY", "DD_SITE", "ZIPPIE_TAGS", "MUSTER_BASE_URL"):
        if name in overrides:
            env[name] = overrides[name]
        else:
            env.pop(name, None)
    return subprocess.run(
        ["bash", str(FIRST_BOOT), "secrets", "198.51.100.10"],
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )


def test_first_boot_secrets_merge_keeps_unknown_env_lines(tmp_path: Path) -> None:
    """#650: the secrets step overwrote /etc/zippie/env with the telemetry
    exports alone, so a router set up with it never refreshed from muster.
    The step merges now: the four lines it owns are replaced, every other
    line survives, MUSTER_BASE_URL comes from the environment, and no value
    rides a command line."""
    bin_dir, argv_log, fake_env = _write_env_merge_ssh_stub(tmp_path)
    res = _run_secrets_with_env(
        bin_dir,
        {
            "DD_API_KEY": "newtelemetrykey",
            "ZIPPIE_TAGS": "fresh",
            "MUSTER_BASE_URL": "https://muster.example.net",
        },
    )
    assert res.returncode == 0, res.stdout + res.stderr
    assert "secrets are done" in res.stdout
    merged = fake_env.read_text()
    assert "export DD_API_KEY=newtelemetrykey" in merged
    assert "export DD_SITE=datadoghq.com" in merged, "the default site filled in"
    assert "export ZIPPIE_TAGS=fresh" in merged
    assert "export MUSTER_BASE_URL=https://muster.example.net" in merged
    assert "export SOMETHING_ELSE=keepme" in merged, "an unknown line did not survive"
    assert "# written by hand" in merged, "a comment did not survive"
    assert "oldtelemetrykey" not in merged, "the owned line was not replaced"
    assert "newtelemetrykey" not in argv_log.read_text(), "a value rode a command line"
    assert stat.S_IMODE(fake_env.stat().st_mode) == 0o600


def test_first_boot_secrets_muster_url_alone_leaves_telemetry_lines(tmp_path: Path) -> None:
    """Setting the muster URL on a router whose telemetry is already
    configured must not turn that telemetry off: an owned line with no new
    value this run stays exactly as it is."""
    bin_dir, _argv_log, fake_env = _write_env_merge_ssh_stub(tmp_path)
    res = _run_secrets_with_env(bin_dir, {"MUSTER_BASE_URL": "https://muster.example.net"})
    assert res.returncode == 0, res.stdout + res.stderr
    merged = fake_env.read_text()
    assert "export DD_API_KEY=oldtelemetrykey" in merged
    assert "export ZIPPIE_TAGS=stale" in merged
    assert "export MUSTER_BASE_URL=https://muster.example.net" in merged


def test_a_hand_set_site_survives_a_run_that_gives_none(tmp_path: Path) -> None:
    """Review finding (1) on #897: DD_SITE was the one owned line whose
    default traveled on every run, so a site set by hand on the router was
    overwritten with datadoghq.com even when this run gave none. The run
    sends DD_SITE empty like the other owned values; the default fills only
    a file that has no site line at all."""
    bin_dir, _argv_log, fake_env = _write_env_merge_ssh_stub(tmp_path)
    merged_old = fake_env.read_text()
    fake_env.write_text(merged_old + "export DD_SITE=https://dd.example/custom\n")
    res = _run_secrets_with_env(bin_dir, {"MUSTER_BASE_URL": "https://muster.example.net"})
    assert res.returncode == 0, res.stdout + res.stderr
    merged = fake_env.read_text()
    assert "export DD_SITE=https://dd.example/custom" in merged, "a hand-set site was overwritten"
    assert "datadoghq.com" not in merged, "the default rode a run that gave no site"


def test_a_failed_write_never_reaches_the_mv(tmp_path: Path) -> None:
    """Review finding (4) on #897, merge-1's own: the mv ran even when a
    write before it failed, so a full disk could leave a short file in
    place of the whole env. set -e now stands between the writes and the
    mv: the first failed write aborts, the old file stays, and the boot
    script dies loudly instead of shipping half an env."""
    bin_dir, _argv_log, fake_env = _write_env_merge_ssh_stub(tmp_path)
    before = fake_env.read_text()
    fake_env.parent.chmod(0o555)
    try:
        res = _run_secrets_with_env(
            bin_dir,
            {"DD_API_KEY": "newtelemetrykey", "MUSTER_BASE_URL": "https://muster.example.net"},
        )
    finally:
        fake_env.parent.chmod(0o755)
    assert res.returncode != 0, "a failed write did not stop the boot script"
    assert fake_env.read_text() == before, "the old env was not left in place"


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
