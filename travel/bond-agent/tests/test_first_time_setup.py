"""Offline integration tests for first-time home + travel setup.

Exercises the exact flow documented in README.md without root or live WANs:
  zippie_home.py init --public-endpoint home.example.com
  zippie_home.py add-client travel-pi
  zippie import <bundle>           (without --force)
  load_config(<dest>/zippie.toml)

Covers a fresh device (as left by scripts/install-travel.sh), a device where
configs/examples/zippie.toml was pre-copied to zippie.toml, and a subsequent
server rekey on an already-configured device.
"""

from __future__ import annotations

import argparse
import importlib.util
import os
import shutil
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))

from zippie import cli  # noqa: E402
from zippie.config import load_config  # noqa: E402

REPO = Path(__file__).resolve().parents[3]
HOME_SCRIPT = REPO / "home/bond-server/zippie_home.py"
EXAMPLE_TOML = REPO / "configs/examples/zippie.toml"
INSTALL_TRAVEL = REPO / "scripts/install-travel.sh"


@pytest.fixture()
def home_mod(tmp_path, monkeypatch):
    monkeypatch.setenv("ZIPPIE_ALLOW_NONROOT", "1")
    monkeypatch.setenv("ZIPPIE_DRY_RUN", "0")
    monkeypatch.setenv("ZIPPIE_HOME_STATE", str(tmp_path / "home-state"))
    monkeypatch.setenv("ZIPPIE_HOME_WG_DIR", str(tmp_path / "home-wg"))
    spec = importlib.util.spec_from_file_location("zippie_home_setup_uut", HOME_SCRIPT)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    mod.run = lambda args, check=True, input_text=None: SimpleNamespace(
        stdout="", stderr="", returncode=0
    )
    mod.which = lambda name: None
    return mod


def _provision_bundle(home_mod, state_dir: Path, *, force_init: bool = False) -> Path:
    init_argv = ["init", "--public-endpoint", "home.example.com"]
    if force_init:
        init_argv.append("--force")
    init_args = home_mod.build_parser().parse_args(init_argv)
    assert init_args.func(init_args) == 0

    add_args = home_mod.build_parser().parse_args(["add-client", "travel-pi"])
    assert add_args.func(add_args) == 0

    bundle_path = state_dir / "clients" / "travel-pi.client.json"
    assert bundle_path.is_file()
    return bundle_path


def _run_import(bundle_path: Path, dest_dir: Path) -> int:
    return cli.cmd_import(
        argparse.Namespace(
            bundle=str(bundle_path),
            dest=str(dest_dir),
            force=False,
            config_template=None,
        )
    )


def test_fresh_first_time_setup_loads_keys_and_ports(home_mod, tmp_path):
    state_dir = tmp_path / "home-state"
    bundle_path = _provision_bundle(home_mod, state_dir)

    dest_dir = tmp_path / "etc-zippie"
    assert _run_import(bundle_path, dest_dir) == 0

    assert oct((dest_dir / "keys.json").stat().st_mode)[-3:] == "600"
    assert oct((dest_dir / "client.json").stat().st_mode)[-3:] == "600"

    cfg = load_config(dest_dir / "zippie.toml")
    assert cfg.home.endpoint == "home.example.com"
    assert cfg.home.ports == [51820, 51821, 51822, 51823]
    assert cfg.home.server_public_key
    assert [(p.name, p.port) for p in cfg.paths] == [
        ("starlink", 51820),
        ("tmobile", 51821),
        ("verizon", 51822),
    ]
    for path in cfg.paths:
        assert path.private_key, f"path {path.name} missing private_key"
        assert path.public_key, f"path {path.name} missing public_key"
        assert path.address_cidr, f"path {path.name} missing address_cidr"


def test_import_replaces_precopied_example_config(home_mod, tmp_path, capsys):
    state_dir = tmp_path / "home-state"
    bundle_path = _provision_bundle(home_mod, state_dir)

    dest_dir = tmp_path / "etc-zippie"
    dest_dir.mkdir(parents=True)
    shutil.copy(EXAMPLE_TOML, dest_dir / "zippie.toml")

    capsys.readouterr()
    assert _run_import(bundle_path, dest_dir) == 0
    captured = capsys.readouterr()
    assert "replacing placeholder [[paths]]" in captured.out
    assert "WARNING:" not in captured.err

    cfg = load_config(dest_dir / "zippie.toml")
    assert [(p.name, p.port) for p in cfg.paths] == [
        ("starlink", 51820),
        ("tmobile", 51821),
        ("verizon", 51822),
    ]
    for path in cfg.paths:
        assert path.private_key, f"path {path.name} missing private_key"
        assert path.public_key, f"path {path.name} missing public_key"


def test_rekey_after_first_time_setup_preserves_hand_edited_ssids(home_mod, tmp_path):
    state_dir = tmp_path / "home-state"
    bundle_v1 = _provision_bundle(home_mod, state_dir)

    dest_dir = tmp_path / "etc-zippie"
    assert _run_import(bundle_v1, dest_dir) == 0
    cfg_v1 = load_config(dest_dir / "zippie.toml")

    toml_path = dest_dir / "zippie.toml"
    toml_path.write_text(
        toml_path.read_text(encoding="utf-8").replace('ssid = "STARLINK"', 'ssid = "CabinWifi"'),
        encoding="utf-8",
    )

    bundle_v2 = _provision_bundle(home_mod, state_dir, force_init=True)
    assert _run_import(bundle_v2, dest_dir) == 0

    cfg_v2 = load_config(dest_dir / "zippie.toml")
    assert cfg_v2.home.server_public_key != cfg_v1.home.server_public_key
    assert cfg_v2.paths[0].match.ssid == "CabinWifi"
    assert [(p.name, p.port) for p in cfg_v2.paths] == [
        ("starlink", 51820),
        ("tmobile", 51821),
        ("verizon", 51822),
    ]
    for path in cfg_v2.paths:
        assert path.private_key


def test_install_travel_script_installs_example_without_creating_zippie_toml():
    script = INSTALL_TRAVEL.read_text(encoding="utf-8")
    assert "/etc/zippie/zippie.toml.example" in script
    assert 'configs/examples/zippie.toml" /etc/zippie/zippie.toml\n' not in script
