"""Bare-host packet-mode transport, systemd unit, and GL-MT3000 provisioning tests."""

from __future__ import annotations

import argparse
import importlib.util
import json
import os
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))

from zippie import cli  # noqa: E402
from zippie.agent import BondAgent  # noqa: E402
from zippie.config import load_config  # noqa: E402

REPO = Path(__file__).resolve().parents[3]
HOME_SCRIPT = REPO / "home/bond-server/zippie_home.py"
INSTALL_HOME = REPO / "scripts/install-home.sh"
TRANSPORT_UNIT = REPO / "home/bond-server/systemd/zippie-home-transport.service"
GL_MT3000_TOML = REPO / "travel/gl-mt3000/zippie.toml"


def _load_home_mod():
    spec = importlib.util.spec_from_file_location("zippie_home_bare_uut", HOME_SCRIPT)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _cmd(mod, argv: list[str]) -> int:
    args = mod.build_parser().parse_args(argv)
    return args.func(args)


@pytest.fixture()
def bare_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    state = tmp_path / "state"
    wg = tmp_path / "wg"
    monkeypatch.setenv("ZIPPIE_ALLOW_NONROOT", "1")
    monkeypatch.setenv("ZIPPIE_HOME_STATE", str(state))
    monkeypatch.setenv("ZIPPIE_HOME_WG_DIR", str(wg))
    monkeypatch.delenv("ZIPPIE_TRANSPORT_PORT", raising=False)
    monkeypatch.delenv("ZIPPIE_TRANSPORT_PUBLIC_PORTS", raising=False)

    mod = _load_home_mod()
    calls: list[list[str]] = []

    def fake_run(args, check=True, input_text=None):
        calls.append(list(args))
        return SimpleNamespace(stdout="", stderr="", returncode=0)

    mod.run = fake_run
    mod.which = lambda _name: None
    return SimpleNamespace(mod=mod, state=state, wg=wg, calls=calls)


def test_install_home_script_installs_transport_modules_and_unit():
    text = INSTALL_HOME.read_text(encoding="utf-8")
    expected_modules = [
        "__init__.py",
        "auth.py",
        "classify.py",
        "datapath.py",
        "egress.py",
        "home_transport.py",
        "retransmit.py",
        "transport.py",
    ]
    assert "/opt/zippie-home/zippie" in text
    for mod_name in expected_modules:
        assert mod_name in text
    assert "zippie-home-transport.service" in text


def test_transport_systemd_unit_ordering_and_condition():
    text = TRANSPORT_UNIT.read_text(encoding="utf-8")
    assert "After=network-online.target zippie-home.service" in text
    assert "ConditionPathExists=/var/lib/zippie-home/transport.env" in text
    assert "EnvironmentFile=/var/lib/zippie-home/transport.env" in text
    assert "Environment=PYTHONPATH=/opt/zippie-home" in text
    assert "python3 -m zippie.home_transport" in text
    assert "Restart=on-failure" in text


def test_cmd_up_writes_transport_env_and_redirects_in_packet_mode(bare_home):
    mod = bare_home.mod
    assert (
        _cmd(
            mod,
            ["init", "--public-endpoint", "home.zippie.test", "--transport-port", "51831"],
        )
        == 0
    )
    assert _cmd(mod, ["up"]) == 0

    env_path = bare_home.state / "transport.env"
    assert env_path.is_file()
    assert env_path.stat().st_mode & 0o777 == 0o600
    assert env_path.read_text(encoding="utf-8") == (
        "ZIPPIE_TRANSPORT_PORT=51831\nZIPPIE_WG_SERVER_PORT=51820\n"
    )
    redirect = (bare_home.state / "redirect-ports.sh").read_text(encoding="utf-8")
    assert "-i eth0 -p udp --dport 51820 -j REDIRECT --to-ports 51831" in redirect
    assert "-i eth0 -p udp --dport 51823 -j REDIRECT --to-ports 51831" in redirect


def test_cmd_up_removes_stale_transport_env_in_route_mode(bare_home):
    mod = bare_home.mod
    assert _cmd(mod, ["init", "--public-endpoint", "home.zippie.test"]) == 0

    env_path = bare_home.state / "transport.env"
    env_path.write_text("ZIPPIE_TRANSPORT_PORT=51831\n", encoding="utf-8")
    assert _cmd(mod, ["up"]) == 0
    assert not env_path.exists()


def _write_gl_mt3000_toml_with_keys(dest: Path, server_pub: str) -> Path:
    text = GL_MT3000_TOML.read_text(encoding="utf-8")
    text = text.replace('endpoint = "dns-e.example-home.invalid"', 'endpoint = "home.zippie.test"')
    text = text.replace(
        'server_public_key = "<server-public-key>"', f'server_public_key = "{server_pub}"'
    )
    toml_path = dest / "zippie.toml"
    toml_path.write_text(text, encoding="utf-8")
    return toml_path


def test_add_client_gl_mt3000_profile_loads_cleanly_in_packet_mode(bare_home, tmp_path: Path):
    mod = bare_home.mod
    assert (
        _cmd(
            mod,
            [
                "init",
                "--public-endpoint",
                "home.zippie.test",
                "--transport-port",
                "51831",
                "--network",
                "198.51.100.0/24",
                "--server-address",
                "198.51.100.1/24",
            ],
        )
        == 0
    )
    assert _cmd(mod, ["add-client", "travel-router", "--profile", "gl-mt3000"]) == 0

    bundle_path = bare_home.state / "clients" / "travel-router.client.json"
    bundle = json.loads(bundle_path.read_text(encoding="utf-8"))
    assert [p["name"] for p in bundle["client"]["paths"]] == [
        "ethernet",
        "hotspot",
        "hotspot-2ghz",
    ]

    scratch = tmp_path / "import-scratch"
    scratch.mkdir()
    assert (
        cli.cmd_import(argparse.Namespace(bundle=str(bundle_path), dest=str(scratch), force=False))
        == 0
    )

    router_dir = tmp_path / "router-etc"
    router_dir.mkdir()
    (router_dir / "keys.json").write_text(
        (scratch / "keys.json").read_text(encoding="utf-8"), encoding="utf-8"
    )
    toml_path = _write_gl_mt3000_toml_with_keys(router_dir, bundle["home"]["server_public_key"])

    cfg = load_config(toml_path)
    cfg.state_dir = str(tmp_path / "agent-state")
    agent = BondAgent(cfg)
    priv, addr = agent._packet_identity()
    assert priv == bundle["client"]["paths"][0]["private_key"]
    assert addr == "198.51.100.2/32"


def test_add_client_default_paths_and_profile_exclusivity(bare_home):
    mod = bare_home.mod
    assert _cmd(mod, ["init", "--public-endpoint", "home.zippie.test"]) == 0
    assert _cmd(mod, ["add-client", "travel-pi"]) == 0

    bundle = json.loads((bare_home.state / "clients" / "travel-pi.client.json").read_text())
    assert [p["name"] for p in bundle["client"]["paths"]] == ["starlink", "tmobile", "verizon"]

    with pytest.raises(SystemExit) as exc_info:
        mod.build_parser().parse_args(
            ["add-client", "other", "--paths", "ethernet", "--profile", "gl-mt3000"]
        )
    assert exc_info.value.code == 2
