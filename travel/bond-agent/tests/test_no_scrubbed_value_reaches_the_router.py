"""The repo is public and describes a private router, so it lies about identity.

On 2026-08-29 one of those lies reached the travel router. `server_public_key` arrived as the
literal `<server-public-key>`, `wg setconf` rejected it, the bond never came up,
and because zippie owns the router's only default route the box left the network.
Recovery took physical access.

The fix for that caught one field. The same bug was still armed one field over,
and was found by dry-running the deploy against the router on the same day: the
repo also ships `endpoint = "dns-e.example-home.invalid"` and a `lan_endpoints`
block on 192.0.2.0/24. `.invalid` can never resolve (RFC 2606) and 192.0.2.0/24
is documentation space (RFC 5737), so a deploy would have pointed the bond at a
name with no answer - the identical outage, and at that time `deploy.travel-router.yml` ran on
every push to main that touched `travel/`.

The previous guard could not have caught it. It looked for the SHAPE of one
placeholder, `= "<...>"`, and `"dns-e.example-home.invalid"` is not that shape.
It is not a placeholder at all. It is a scrub, and a scrub parses perfectly.

These tests run the deploy script's OWN renderer - extracted from the script, not
reimplemented - against fixtures, so what is asserted is what ships.
"""

from __future__ import annotations

import contextlib
import io
import json
import re
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from types import CodeType

import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]
DEPLOY = REPO_ROOT / "scripts" / "deploy-openwrt.sh"
LIVE_CONFIG_IN_REPO = REPO_ROOT / "travel" / "gl-mt3000" / "zippie.toml"

REAL_KEY = "cMkhUCDaGTjInWtCEG8TpMRo40f5BimY1IWKZ18rmmc="


@dataclass(frozen=True)
class _CompiledHeredoc:
    path: Path
    code: CodeType


def _run_heredoc(heredoc: _CompiledHeredoc, *args: str) -> tuple[int, str, str]:
    """Execute a compiled heredoc in-process with isolated globals and argv."""
    stdout_buf = io.StringIO()
    stderr_buf = io.StringIO()
    old_argv = sys.argv
    sys.argv = [str(heredoc.path), *args]
    returncode = 0
    try:
        with contextlib.redirect_stdout(stdout_buf), contextlib.redirect_stderr(stderr_buf):
            exec(heredoc.code, {"__name__": "__main__", "__file__": str(heredoc.path)})  # noqa: S102
    except SystemExit as exc:
        if exc.code is None:
            returncode = 0
        elif isinstance(exc.code, int):
            returncode = exc.code
        else:
            stderr_buf.write(f"{exc.code}\n")
            returncode = 1
    finally:
        sys.argv = old_argv
    return returncode, stdout_buf.getvalue(), stderr_buf.getvalue()


@pytest.fixture(scope="module")
def renderer(tmp_path_factory) -> _CompiledHeredoc:
    """The renderer as the script actually runs it.

    EXTRACTED RATHER THAN REIMPLEMENTED. A copy of this logic in the test suite
    would pass forever while the script shipped something else - which is the
    exact failure mode ("the file is documentation of an intention, and nothing
    said so") that made the config a deployed artifact in the first place.
    """
    text = DEPLOY.read_text()
    body = text.split(
        'python3 - "${CONFIG_SRC}" "${LIVE_CONFIG}" "${RENDERED_CONFIG}" <<\'RENDER\'\n', 1
    )
    assert len(body) == 2, "the config renderer is no longer a RENDER heredoc"
    script = body[1].split("\nRENDER\n", 1)[0]
    out = tmp_path_factory.mktemp("renderer") / "render.py"
    out.write_text(script)
    return _CompiledHeredoc(path=out, code=compile(script, str(out), "exec"))


def render(renderer: _CompiledHeredoc, repo: str, live: str, tmp_path: Path):
    """Run it. Returns (returncode, stdout+stderr, rendered text or None)."""
    repo_file = tmp_path / "repo.toml"
    live_file = tmp_path / "live.toml"
    out_file = tmp_path / "out.toml"
    repo_file.write_text(repo)
    live_file.write_text(live)
    returncode, stdout, stderr = _run_heredoc(
        renderer, str(repo_file), str(live_file), str(out_file)
    )
    rendered = out_file.read_text() if out_file.exists() else None
    return returncode, stdout + stderr, rendered


LIVE = f"""[home]
endpoint = "dns-e.realhome.net"
server_public_key = "{REAL_KEY}"
"""


def test_a_scrubbed_endpoint_is_replaced_by_the_router_s_own(renderer, tmp_path):
    """THE ONE THAT WAS STILL ARMED. `.invalid` is reserved by RFC 2606 and can
    never resolve, so a bond pointed at it can never form."""
    repo = f'[home]\nendpoint = "dns-e.example-home.invalid"\nserver_public_key = "{REAL_KEY}"\n'
    code, output, rendered = render(renderer, repo, LIVE, tmp_path)
    assert code == 0, output
    assert 'endpoint = "dns-e.realhome.net"' in rendered
    assert "invalid" not in rendered


def test_a_scrubbed_key_is_still_replaced(renderer, tmp_path):
    """The 2026-08-29 field itself, kept working by the generalised path."""
    repo = '[home]\nendpoint = "dns-e.realhome.net"\nserver_public_key = "<server-public-key>"\n'
    code, output, rendered = render(renderer, repo, LIVE, tmp_path)
    assert code == 0, output
    assert f'server_public_key = "{REAL_KEY}"' in rendered


def test_a_scrubbed_field_the_router_cannot_supply_stops_the_deploy(renderer, tmp_path):
    """A router with nothing to preserve must not be deployed to.

    The alternative is shipping the scrub, which is the outage. Refusing costs a
    red build; shipping costs physical access to a router in a hotel.
    """
    repo = '[home]\nendpoint = "dns-e.example-home.invalid"\n'
    code, output, _ = render(renderer, repo, "[home]\n", tmp_path)
    assert code != 0
    assert "no real value to preserve" in output
    assert "NOTHING was sent" in output


def test_a_router_holding_its_own_scrub_is_not_treated_as_a_real_value(renderer, tmp_path):
    """The router's copy is only useful if it is REAL.

    A router that was already deployed to with a scrubbed value would otherwise
    have that value read back and re-rendered as though it were the truth -
    laundering the outage into a config that looks preserved.
    """
    repo = '[home]\nendpoint = "dns-e.example-home.invalid"\n'
    live = '[home]\nendpoint = "other.example-home.invalid"\n'
    code, output, _ = render(renderer, repo, live, tmp_path)
    assert code != 0
    assert "no real value to preserve" in output


def test_a_documentation_lan_endpoints_block_is_removed_not_shipped(renderer, tmp_path):
    """OPTIONAL, so removal restores exactly today's behaviour.

    Shipping 192.0.2.0/24 would leave a matcher that matches nothing while
    reading, to anybody looking, as configured - which is worse than absent.
    """
    repo = (
        '[home]\nendpoint = "dns-e.realhome.net"\n'
        f'server_public_key = "{REAL_KEY}"\n'
        "lan_endpoints = [\n"
        '    { network = "192.0.2.0/24", address = "192.0.2.141", port = 51931 },\n'
        "]\n"
    )
    code, output, rendered = render(renderer, repo, LIVE, tmp_path)
    assert code == 0, output
    assert "lan_endpoints" not in rendered
    assert "192.0.2." not in rendered


def test_a_real_lan_endpoints_block_on_the_router_is_preserved(renderer, tmp_path):
    """Removal is the fallback, not the policy. A router that HAS the block keeps
    it, or every deploy would silently undo the operator's configuration."""
    real_block = (
        "lan_endpoints = [\n"
        '    { network = "10.99.30.0/24", address = "10.99.30.11", port = 51931 },\n'
        "]\n"
    )
    repo = (
        '[home]\nendpoint = "dns-e.realhome.net"\n'
        f'server_public_key = "{REAL_KEY}"\n'
        "lan_endpoints = [\n"
        '    { network = "192.0.2.0/24", address = "192.0.2.141", port = 51931 },\n'
        "]\n"
    )
    code, output, rendered = render(renderer, repo, LIVE + real_block, tmp_path)
    assert code == 0, output
    assert "10.99.30.11" in rendered
    assert "192.0.2." not in rendered


@pytest.mark.parametrize(
    "value",
    [
        "host.invalid",  # RFC 2606
        "thing.example",  # RFC 6761
        "box.test",  # RFC 6761
        "example.com",  # RFC 2606
        "198.51.100.7",  # RFC 5737
        "203.0.113.33",  # RFC 5737
        "2001:db8::1",  # RFC 3849
    ],
)
def test_any_reserved_value_that_survives_stops_the_deploy(renderer, tmp_path, value):
    """THE LAST WORD, AND IT KNOWS NO FIELD NAMES.

    A closed list of names is a list somebody will forget to extend - which is
    exactly how `endpoint` was missed when `server_public_key` was fixed. This
    walks the PARSED config, so the next scrubbed field is a failed deploy on a
    runner rather than a router in a hotel with no uplink.
    """
    repo = (
        '[home]\nendpoint = "dns-e.realhome.net"\n'
        f'server_public_key = "{REAL_KEY}"\n'
        f'\n[agent]\nsomething_new = "{value}"\n'
    )
    code, output, _ = render(renderer, repo, LIVE, tmp_path)
    assert code != 0, f"{value} was allowed through"
    assert "reserved for documentation" in output
    assert "NOTHING was sent" in output


def test_reserved_values_in_COMMENTS_are_not_findings(renderer, tmp_path):
    """The guard reads values, not text, and it has to.

    `zippie.toml` explains the home-over-the-wire behaviour using 203.0.113.33
    in prose. A textual check would refuse the repo's own documentation and the
    fix would be to delete the explanation, which is the wrong direction.
    """
    repo = (
        "# the house's public address is 203.0.113.33 and 192.0.2.0/24 is the LAN\n"
        "# see also pathbond.ts.example-home.invalid\n"
        '[home]\nendpoint = "dns-e.realhome.net"\n'
        f'server_public_key = "{REAL_KEY}"\n'
    )
    code, output, rendered = render(renderer, repo, LIVE, tmp_path)
    assert code == 0, output
    assert "203.0.113.33" in rendered, "the comment was stripped"


def test_the_real_repo_config_renders_against_a_realistic_router(renderer, tmp_path):
    """Against the file that actually ships, not only fixtures.

    This is the test that would have gone red before the endpoint scrub was
    found: the repo's own config, rendered against a router holding real values,
    must come out with nothing reserved in it.
    """
    live = f'[home]\nendpoint = "dns-e.realhome.net"\nserver_public_key = "{REAL_KEY}"\n'
    code, output, rendered = render(renderer, LIVE_CONFIG_IN_REPO.read_text(), live, tmp_path)
    assert code == 0, output
    values = [
        line
        for line in rendered.splitlines()
        if not line.lstrip().startswith("#") and re.search(r"=\s*\S", line)
    ]
    for line in values:
        assert ".invalid" not in line, f"a reserved value ships in: {line.strip()}"
        assert "192.0.2." not in line, f"a reserved value ships in: {line.strip()}"


def test_the_repo_config_is_still_valid_toml_after_rendering(renderer, tmp_path):
    """Removing a block by regex is exactly the sort of edit that can leave a
    dangling bracket, and the agent needs this file to start - so a malformed
    render is a router with no agent."""
    try:
        import tomllib
    except ModuleNotFoundError:
        import tomli as tomllib
    code, output, rendered = render(
        renderer,
        LIVE_CONFIG_IN_REPO.read_text(),
        f'[home]\nendpoint = "dns-e.realhome.net"\nserver_public_key = "{REAL_KEY}"\n',
        tmp_path,
    )
    assert code == 0, output
    tomllib.loads(rendered)


def test_the_live_config_is_read_before_anything_is_sent(deploy_text=None):
    """The renderer needs the router's values, so the deploy has to fetch them -
    and it must do so before the arming block, since a render that fails must
    leave the router completely untouched."""
    text = DEPLOY.read_text()
    fetch = text.index('> "${LIVE_CONFIG}"')
    arm = text.index('say "arming the rollback"')
    copy = text.index('say "copying package"')
    assert fetch < arm < copy


def test_ports_and_home_port_are_substituted_when_present_in_identity(renderer, tmp_path):
    """Bare-host exits default to 51820-51823; --identity can override the repo's 51900 defaults."""
    try:
        import tomllib
    except ModuleNotFoundError:
        import tomli as tomllib

    identity = (
        '[home]\nendpoint = "dns-e.realhome.net"\n'
        f'server_public_key = "{REAL_KEY}"\n'
        "ports = [51820, 51821, 51822, 51823]\n"
        "\n[policy]\nhome_port = 51820\n"
    )
    code, output, rendered = render(renderer, LIVE_CONFIG_IN_REPO.read_text(), identity, tmp_path)
    assert code == 0, output
    parsed = tomllib.loads(rendered)
    assert parsed["home"]["ports"] == [51820, 51821, 51822, 51823]
    assert parsed["policy"]["home_port"] == 51820


def test_ports_and_home_port_defaults_are_byte_identical_when_absent_or_matching(
    renderer, tmp_path
):
    """Live GL-MT3000 auto-deploy must stay byte-identical when ports/home_port are omitted or unchanged."""
    repo_text = LIVE_CONFIG_IN_REPO.read_text()
    live_omitted = f'[home]\nendpoint = "dns-e.realhome.net"\nserver_public_key = "{REAL_KEY}"\n'
    live_matching = (
        f"{live_omitted}ports = [51900, 51901, 51902, 51903]\n\n[policy]\nhome_port = 51902\n"
    )
    dir_a = tmp_path / "a"
    dir_b = tmp_path / "b"
    dir_a.mkdir()
    dir_b.mkdir()
    code_a, out_a, rendered_a = render(renderer, repo_text, live_omitted, dir_a)
    code_b, out_b, rendered_b = render(renderer, repo_text, live_matching, dir_b)
    assert code_a == 0, out_a
    assert code_b == 0, out_b
    assert rendered_a == rendered_b
    assert "ports = [51900, 51901, 51902, 51903]\n" in rendered_a
    assert "home_port = 51902\n" in rendered_a


@pytest.fixture(scope="module")
def bundle_extractor(tmp_path_factory) -> _CompiledHeredoc:
    """The --client-bundle extractor as deploy-openwrt.sh actually runs it."""
    text = DEPLOY.read_text()
    body = text.split(
        'python3 - "${CLIENT_BUNDLE_FILE}" "${LIVE_CONFIG}" <<\'BUNDLE\' \\\n'
        '    || die "--client-bundle ${CLIENT_BUNDLE_FILE} could not be parsed. NOTHING was sent."\n',
        1,
    )
    assert len(body) == 2, "the client-bundle extractor is no longer a BUNDLE heredoc"
    script = body[1].split("\nBUNDLE\n", 1)[0]
    out = tmp_path_factory.mktemp("bundle_extractor") / "extract.py"
    out.write_text(script)
    return _CompiledHeredoc(path=out, code=compile(script, str(out), "exec"))


def extract_bundle(
    bundle_extractor: _CompiledHeredoc, bundle_file: Path, out_file: Path
) -> tuple[int, str]:
    """Run the extracted BUNDLE heredoc in-process and return (returncode, stdout+stderr)."""
    returncode, stdout, stderr = _run_heredoc(bundle_extractor, str(bundle_file), str(out_file))
    return returncode, stdout + stderr


def test_invalid_identity_port_stops_the_deploy(renderer, tmp_path):
    identity = (
        '[home]\nendpoint = "dns-e.realhome.net"\n'
        f'server_public_key = "{REAL_KEY}"\n'
        "\n[policy]\nhome_port = 70000\n"
    )
    code, output, _ = render(renderer, LIVE_CONFIG_IN_REPO.read_text(), identity, tmp_path)
    assert code != 0
    assert "invalid home_port port 70000" in output
    assert "NOTHING was sent" in output


def test_identity_with_single_quotes_inline_comments_and_single_line_lan_endpoints(
    renderer, tmp_path
):
    """Valid TOML with single quotes, inline comments, and single-line lan_endpoints renders cleanly."""
    try:
        import tomllib
    except ModuleNotFoundError:
        import tomli as tomllib

    identity = (
        "[home]\n"
        "endpoint = 'dns-e.realhome.net'  # home exit\n"
        f"server_public_key = '{REAL_KEY}'  # wireguard key\n"
        "lan_endpoints = [{ network = '10.99.30.0/24', address = '10.99.30.11', port = 51931 }]  # leak-guard-allow: test fixture\n"
    )
    code, output, rendered = render(renderer, LIVE_CONFIG_IN_REPO.read_text(), identity, tmp_path)
    assert code == 0, output
    parsed = tomllib.loads(rendered)
    assert parsed["home"]["endpoint"] == "dns-e.realhome.net"
    assert parsed["home"]["server_public_key"] == REAL_KEY
    assert parsed["home"]["lan_endpoints"] == [
        {
            "network": "10.99.30.0/24",  # leak-guard-allow: test fixture
            "address": "10.99.30.11",  # leak-guard-allow: test fixture
            "port": 51931,
        }
    ]
    # Repo comments must remain intact after substitution.
    assert "# HOME OVER THE WIRE" in rendered


def test_invalid_toml_in_identity_stops_the_deploy(renderer, tmp_path):
    bad_identity = '[home]\nendpoint = "unterminated\n'
    code, output, _ = render(renderer, LIVE_CONFIG_IN_REPO.read_text(), bad_identity, tmp_path)
    assert code != 0
    assert "not valid TOML" in output
    assert "NOTHING was sent" in output


def test_client_bundle_extracts_home_identity_and_renders(bundle_extractor, renderer, tmp_path):
    try:
        import tomllib
    except ModuleNotFoundError:
        import tomli as tomllib

    bundle_file = tmp_path / "client.json"
    extracted_file = tmp_path / "extracted.toml"
    bundle_file.write_text(
        json.dumps(
            {
                "home": {
                    "endpoint": "vpn.realhome.net",
                    "server_public_key": REAL_KEY,
                    "ports": [51820, 51821],
                }
            }
        )
    )
    ext_code, ext_out = extract_bundle(bundle_extractor, bundle_file, extracted_file)
    assert ext_code == 0, ext_out

    code, output, rendered = render(
        renderer, LIVE_CONFIG_IN_REPO.read_text(), extracted_file.read_text(), tmp_path
    )
    assert code == 0, output
    parsed = tomllib.loads(rendered)
    assert parsed["home"]["endpoint"] == "vpn.realhome.net"
    assert parsed["home"]["server_public_key"] == REAL_KEY
    assert "lan_endpoints" not in parsed["home"]


def test_client_bundle_refuses_reserved_endpoint_and_missing_fields(
    bundle_extractor, renderer, tmp_path
):
    bad_bundle = tmp_path / "missing.json"
    out_file = tmp_path / "out.toml"
    bad_bundle.write_text(json.dumps({"home": {"endpoint": "vpn.realhome.net"}}))
    ext_code, ext_out = extract_bundle(bundle_extractor, bad_bundle, out_file)
    assert ext_code != 0
    assert "server_public_key" in ext_out

    reserved_bundle = tmp_path / "reserved.json"
    reserved_toml = tmp_path / "reserved.toml"
    reserved_bundle.write_text(
        json.dumps(
            {"home": {"endpoint": "vpn.example-home.invalid", "server_public_key": REAL_KEY}}
        )
    )
    ext2_code, ext2_out = extract_bundle(bundle_extractor, reserved_bundle, reserved_toml)
    assert ext2_code == 0, ext2_out
    code, output, _ = render(
        renderer, LIVE_CONFIG_IN_REPO.read_text(), reserved_toml.read_text(), tmp_path
    )
    assert code != 0
    assert "no real value to preserve" in output
    assert "NOTHING was sent" in output


def test_renderer_subprocess_smoke(renderer, tmp_path):
    """Explicit subprocess smoke test verifying the extracted RENDER CLI entry point."""
    repo_file = tmp_path / "repo.toml"
    live_file = tmp_path / "live.toml"
    out_file = tmp_path / "out.toml"
    repo_file.write_text(
        f'[home]\nendpoint = "dns-e.example-home.invalid"\nserver_public_key = "{REAL_KEY}"\n'
    )
    live_file.write_text(LIVE)
    done = subprocess.run(
        [sys.executable, str(renderer.path), str(repo_file), str(live_file), str(out_file)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert done.returncode == 0, done.stdout + done.stderr
    rendered = out_file.read_text()
    assert 'endpoint = "dns-e.realhome.net"' in rendered
    assert "invalid" not in rendered


def test_client_bundle_and_identity_flags_are_mutually_exclusive(tmp_path):
    res = subprocess.run(
        [
            "bash",
            str(DEPLOY),
            "198.51.100.10",
            "--identity",
            str(tmp_path / "id.toml"),
            "--client-bundle",
            str(tmp_path / "client.json"),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert res.returncode == 2
    assert "cannot pass both --identity and --client-bundle" in res.stderr


def test_secure_console_survives_render(renderer, tmp_path):
    """Use the same certificate, bind and trust records after a package update."""
    try:
        import tomllib
    except ModuleNotFoundError:
        import tomli as tomllib

    live = (
        LIVE
        + """
[agent]
dashboard_host = "127.0.0.1"
dashboard_port = 8000
dashboard_tls_port = 8443
dashboard_tls_cert = "/etc/zippie/tls/console.crt"
dashboard_tls_key = "/etc/zippie/tls/console.key"
dashboard_client_ca = "/etc/zippie/tls/ca.pem"
dashboard_device_records = "/etc/zippie/state/devices.json"
"""
    )
    for _ in range(2):
        code, output, rendered = render(renderer, LIVE_CONFIG_IN_REPO.read_text(), live, tmp_path)
        assert code == 0, output
        agent = tomllib.loads(rendered)["agent"]
        assert agent["dashboard_tls_port"] == 8443
        assert agent["dashboard_port"] == 8000
        assert agent["dashboard_host"] == "127.0.0.1"
        assert agent["dashboard_tls_cert"] == "/etc/zippie/tls/console.crt"
        assert agent["dashboard_tls_key"] == "/etc/zippie/tls/console.key"
        assert agent["dashboard_client_ca"] == "/etc/zippie/tls/ca.pem"
        assert agent["dashboard_device_records"] == "/etc/zippie/state/devices.json"
        live = rendered


@pytest.mark.parametrize(
    "settings",
    [
        "dashboard_tls_port = 8788",
        'dashboard_client_ca = "/etc/zippie/tls/ca.pem"',
        'dashboard_tls_port = 8787\ndashboard_tls_cert = "/cert"\ndashboard_tls_key = "/key"',
        'dashboard_tls_port = true\ndashboard_tls_cert = "/cert"\ndashboard_tls_key = "/key"',
        'dashboard_tls_port = 8788\ndashboard_tls_cert = "/cert"\ndashboard_tls_key = " "',
        'dashboard_tls_port = 8788\ndashboard_tls_cert = "/cert"\ndashboard_tls_key = "/key"\n'
        'dashboard_device_records = "/records"',
    ],
)
def test_invalid_secure_console_stops_render(renderer, tmp_path, settings):
    live = LIVE + "[agent]\n" + settings
    code, _, rendered = render(renderer, LIVE_CONFIG_IN_REPO.read_text(), live, tmp_path)
    assert code != 0
    assert rendered is None


def test_home_refresh_keeps_installed_secure_console(renderer, tmp_path, monkeypatch):
    current = tmp_path / "installed.toml"
    current.write_text(
        '[agent]\ndashboard_host = "127.0.0.1"\ndashboard_tls_port = 8788\n'
        'dashboard_tls_cert = "/cert"\ndashboard_tls_key = "/key"\n'
    )
    monkeypatch.setenv("ZIPPIE_INSTALLED_CONFIG", str(current))
    code, output, rendered = render(renderer, LIVE_CONFIG_IN_REPO.read_text(), LIVE, tmp_path)
    assert code == 0, output
    assert "\ndashboard_tls_port = 8788\n" in rendered
    assert '\ndashboard_host = "127.0.0.1"\n' in rendered


def test_unconfigured_console_keeps_default(renderer, tmp_path):
    code, output, rendered = render(renderer, LIVE_CONFIG_IN_REPO.read_text(), LIVE, tmp_path)
    assert code == 0, output
    assert "\ndashboard_tls_port" not in rendered


DEVICE = "00:00:5e:00:53:01"  # leak-guard-allow: RFC 7042 documentation MAC


def test_the_devices_that_go_first_survive_a_deploy(renderer, tmp_path):
    """Their addresses are on the router alone, so the template cannot bring them."""
    repo = LIVE + '\n[policy]\ndatapath = "packet"\n'
    live = LIVE + f"\n[policy]\nfirst_devices = [\n  '{DEVICE}',  # hall\n]\n"
    code, output, rendered = render(renderer, repo, live, tmp_path)
    assert code == 0, output
    assert rendered.endswith(f'[policy]\nfirst_devices = ["{DEVICE}"]\ndatapath = "packet"\n')
    assert DEVICE not in output, "the log of a deploy is public"
    assert render(renderer, repo, LIVE, tmp_path)[2] == repo


@pytest.mark.parametrize("wrong", ['"kitchen"', f'"{DEVICE}"', '["kitchen"]', "[1]"])
def test_a_wrong_device_stops_the_deploy_and_not_the_agent(renderer, tmp_path, wrong):
    live = LIVE + f"\n[policy]\nfirst_devices = {wrong}\n"
    code, output, _ = render(renderer, LIVE + "\n[policy]\n", live, tmp_path)
    assert code != 0
    assert "first_devices" in output and "NOTHING was sent" in output
