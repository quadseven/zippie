"""`zippie-home revoke-client` takes a client's keys out of service.

Before it existed the only way to stop accepting a travel device was hand
surgery on pb-home0.conf, and `add-client --force` only APPENDS new peers, so a
re-mint after a device was compromised left the old keys working. These tests
drive the real command through the parser on an initialised home server with
nothing shelled out, like test_home_conf_refresh.py.
"""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

REPO = Path(__file__).resolve().parents[3]
HOME_SCRIPT = REPO / "home/bond-server/zippie_home.py"


def _load():
    spec = importlib.util.spec_from_file_location("zippie_home_revoke_uut", HOME_SCRIPT)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _cmd(mod, argv):
    args = mod.build_parser().parse_args(argv)
    return args.func(args)


@pytest.fixture()
def home(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("ZIPPIE_ALLOW_NONROOT", "1")
    monkeypatch.setenv("ZIPPIE_HOME_STATE", str(tmp_path / "state"))
    monkeypatch.setenv("ZIPPIE_HOME_WG_DIR", str(tmp_path / "wg"))
    mod = _load()
    calls: list = []
    mod.run = lambda args, check=True, input_text=None: (
        calls.append(list(args)) or SimpleNamespace(stdout="", stderr="", returncode=0)
    )
    mod.which = lambda name: None
    assert (
        _cmd(mod, ["init", "--public-endpoint", "home.zippie.test", "--ports", "51900,51901"]) == 0
    )
    for name in ("alpha", "beta", "gamma"):
        assert _cmd(mod, ["add-client", name, "--paths", "one,two"]) == 0
    capsys.readouterr()
    calls.clear()
    return SimpleNamespace(
        mod=mod,
        conf=tmp_path / "wg" / "pb-home0.conf",
        meta_path=tmp_path / "state" / "server.json",
        clients=tmp_path / "state" / "clients",
        calls=calls,
    )


def _keys(home, name: str) -> list[str]:
    meta = json.loads(home.meta_path.read_text(encoding="utf-8"))
    return [p["public_key"] for p in meta["clients"][name]["paths"]]


def test_revoked_peers_leave_the_conf_and_the_rest_stay(home):
    alpha, beta, gamma = _keys(home, "alpha"), _keys(home, "beta"), _keys(home, "gamma")
    assert _cmd(home.mod, ["revoke-client", "alpha", "gamma"]) == 0
    text = home.conf.read_text(encoding="utf-8")
    for key in alpha + gamma:
        assert key not in text
    for key in beta:
        assert key in text
    assert text.count("[Peer]") == 2
    assert "# client:alpha/" not in text and "# client:beta/one" in text
    assert "[Interface]" in text


def test_server_json_and_bundles_forget_the_client(home):
    assert _cmd(home.mod, ["revoke-client", "beta"]) == 0
    meta = json.loads(home.meta_path.read_text(encoding="utf-8"))
    assert sorted(meta["clients"]) == ["alpha", "gamma"]
    assert not (home.clients / "beta.client.json").exists()
    assert (home.clients / "alpha.client.json").exists()


def test_a_peer_with_no_comment_is_matched_by_key(home):
    """A peer added by hand carries no `# client:` line; it must still go."""
    text = home.conf.read_text(encoding="utf-8")
    home.conf.write_text(
        "".join(
            line
            for line in text.splitlines(keepends=True)
            if not line.startswith("# client:gamma/")
        ),
        encoding="utf-8",
    )
    gamma = _keys(home, "gamma")
    assert _cmd(home.mod, ["revoke-client", "gamma"]) == 0
    text = home.conf.read_text(encoding="utf-8")
    for key in gamma:
        assert key not in text
    assert text.count("[Peer]") == 4


def test_an_unknown_name_changes_nothing(home):
    before_conf = home.conf.read_bytes()
    before_meta = home.meta_path.read_bytes()
    with pytest.raises(SystemExit) as exc:
        _cmd(home.mod, ["revoke-client", "alpha", "nobody"])
    assert "nobody" in str(exc.value)
    assert home.conf.read_bytes() == before_conf
    assert home.meta_path.read_bytes() == before_meta


def test_no_key_is_printed(home, capsys):
    keys = _keys(home, "alpha")
    assert _cmd(home.mod, ["revoke-client", "alpha"]) == 0
    out = capsys.readouterr()
    for key in keys:
        assert key not in out.out and key not in out.err
    assert "revoked alpha: 2 key(s), 2 peer block(s)" in out.out


def test_no_interface_means_no_wg_call(home):
    assert _cmd(home.mod, ["revoke-client", "alpha"]) == 0
    assert not any(c[:1] == ["wg"] for c in home.calls)


def test_keys_left_by_an_earlier_force_mint_are_revoked_too(home):
    """`add-client --force` replaces server.json's keys but leaves the old peers."""
    old = _keys(home, "alpha")
    assert _cmd(home.mod, ["add-client", "alpha", "--paths", "one,two", "--force"]) == 0
    new = _keys(home, "alpha")
    text = home.conf.read_text(encoding="utf-8")
    assert all(k in text for k in old + new)
    assert _cmd(home.mod, ["revoke-client", "alpha"]) == 0
    text = home.conf.read_text(encoding="utf-8")
    assert not any(k in text for k in old + new)


def test_a_live_interface_without_wg_refuses(home):
    home.mod._iface_up = lambda: True
    before = home.conf.read_bytes()
    with pytest.raises(SystemExit) as exc:
        _cmd(home.mod, ["revoke-client", "alpha"])
    assert "wg" in str(exc.value)
    assert home.conf.read_bytes() == before


def _live(home, still: list[str]):
    home.mod._iface_up = lambda: True
    home.mod.which = lambda name: "/usr/bin/wg"

    def fake_run(args, check=True, input_text=None):
        home.calls.append(list(args))
        out = "\n".join(still) if args[:3] == ["wg", "show", "pb-home0"] else ""
        return SimpleNamespace(stdout=out, stderr="", returncode=0)

    home.mod.run = fake_run


def test_live_removal_is_read_back(home):
    keys = _keys(home, "alpha")
    _live(home, still=_keys(home, "beta"))
    assert _cmd(home.mod, ["revoke-client", "alpha"]) == 0
    removed = {c[4] for c in home.calls if c[:3] == ["wg", "set", "pb-home0"] and c[-1] == "remove"}
    assert removed == set(keys)
    assert ["wg", "show", "pb-home0", "peers"] in home.calls


def test_a_peer_still_live_after_removal_fails(home):
    keys = _keys(home, "alpha")
    _live(home, still=keys[:1])
    with pytest.raises(SystemExit) as exc:
        _cmd(home.mod, ["revoke-client", "alpha"])
    assert "still on the running" in str(exc.value)
    meta = json.loads(home.meta_path.read_text(encoding="utf-8"))
    assert "alpha" in meta["clients"], "a failed live removal must not forget the client"
