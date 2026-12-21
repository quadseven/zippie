"""The router keeps its resolver names and its key set through a flash.

These run the real shell helper (travel/gl-mt3000/identity-check.sh) over
fixture keys and a fake `uci`. The keys are made-up strings with made-up
comments: the real key set and the profile id come from a secret source at
deploy time and are never in this public repository.
"""

from __future__ import annotations

import subprocess
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
HELPER = ROOT / "travel" / "gl-mt3000" / "identity-check.sh"
KEEP = ROOT / "travel" / "gl-mt3000" / "zippie.keep"
DEPLOY = ROOT / "scripts" / "deploy-openwrt.sh"
FIRST_BOOT = ROOT / "scripts" / "openwrt-first-boot.sh"
DRIFT = ROOT / "travel" / "gl-mt3000" / "drift-check.sh"

BLOB = "AAAAC3NzaC1lZDI1NTE5AAAAIFIXTUREFIXTUREFIXTUREFIXTUREFIXTUREFIXTURE0"


def key(comment: str | None, kind: str = "ssh-ed25519") -> str:
    return f"{kind} {BLOB} {comment}" if comment is not None else f"{kind} {BLOB}"


def run(script: str, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["sh", "-c", f". {HELPER}; {script}"],
        capture_output=True,
        text=True,
        env={"PATH": "/usr/bin:/bin", **(env or {})},
        check=False,
    )


def test_helper_parses() -> None:
    subprocess.run(["sh", "-n", str(HELPER)], check=True)


def test_key_comments_lists_every_comment_including_spaces(tmp_path: Path) -> None:
    f = tmp_path / "ak"
    f.write_text(f"# header\n\n{key('fixture-b')}\n{key('fixture a with spaces')}\n")
    out = run(f"key_comments {f}")
    assert out.stdout.splitlines() == ["fixture a with spaces", "fixture-b"]


@pytest.mark.parametrize("line", [key(None), "not a key at all", f"command=x {BLOB} c"])
def test_a_key_without_a_comment_or_a_type_is_flagged(tmp_path: Path, line: str) -> None:
    f = tmp_path / "ak"
    f.write_text(line + "\n")
    assert run(f"key_comments {f}").stdout.startswith("(invalid line 1)")


def _keys(tmp_path: Path, have: list[str], want: list[str]) -> tuple[Path, Path]:
    auth, exp = tmp_path / "authorized_keys", tmp_path / "expected"
    auth.write_text("".join(key(c) + "\n" for c in have))
    exp.write_text("".join(c + "\n" for c in want))
    return exp, auth


def test_the_exact_key_set_is_not_drift(tmp_path: Path) -> None:
    exp, auth = _keys(tmp_path, ["fx-one", "fx-two"], ["fx-two", "fx-one"])
    out = run(f"ssh_keys_drift {exp} {auth}")
    assert (out.returncode, out.stdout) == (0, "")


def test_a_missing_and_an_extra_key_are_named_by_comment(tmp_path: Path) -> None:
    exp, auth = _keys(tmp_path, ["fx-one", "fx-stray"], ["fx-one", "fx-two"])
    out = run(f"ssh_keys_drift {exp} {auth}")
    assert out.returncode == 1
    assert sorted(out.stdout.splitlines()) == [
        "ssh key extra: fx-stray",
        "ssh key missing: fx-two",
    ]
    assert BLOB not in out.stdout


def test_a_wiped_authorized_keys_reports_every_expected_key_missing(tmp_path: Path) -> None:
    exp, auth = _keys(tmp_path, [], ["fx-one", "fx-two"])
    out = run(f"ssh_keys_drift {exp} {auth}")
    assert out.returncode == 1
    assert out.stdout.splitlines() == ["ssh key missing: fx-one", "ssh key missing: fx-two"]


def test_no_recorded_expectation_is_drift_not_a_pass(tmp_path: Path) -> None:
    auth = tmp_path / "ak"
    auth.write_text(key("fx-one") + "\n")
    out = run(f"ssh_keys_drift {tmp_path}/absent {auth}")
    assert out.returncode == 1
    assert "no recorded expectation" in out.stdout


# ------------------------------------------------------------------ resolver
GOOD_DNSMASQ = "no-resolv\nserver=127.0.0.1#5342\nadd-mac\nadd-subnet=32,128\n"


def _router(tmp_path: Path, uci: dict[str, str], dnsmasq: str) -> dict[str, str]:
    """A fake uci backed by a table, and a dnsmasq drop-in, as env for the helper."""
    table = tmp_path / "uci.tsv"
    table.write_text("".join(f"{k}\t{v}\n" for k, v in uci.items()))
    fake = tmp_path / "uci"
    fake.write_text(
        '#!/bin/sh\n[ "$1" = -q ] && shift\n[ "$1" = get ] || exit 1\n'
        f"awk -F'\\t' -v k=\"$2\" '$1==k {{print $2; f=1}} END {{exit !f}}' {table}\n"
    )
    fake.chmod(0o755)
    conf = tmp_path / "dnsmasq.conf"
    conf.write_text(dnsmasq)
    return {
        "ZIPPIE_UCI": str(fake),
        "ZIPPIE_DNSMASQ_FILES": str(conf),
        "ZIPPIE_RESOLVER_PORT": "5342",
    }


GOOD_UCI = {
    "nextdns.main.config": "fixtureprofile",
    "nextdns.main.enabled": "1",
    "nextdns.main.setup_router": "1",
    "nextdns.main.report_client_info": "1",
}


def test_the_desired_resolver_state_is_not_drift(tmp_path: Path) -> None:
    out = run("resolver_drift", _router(tmp_path, GOOD_UCI, GOOD_DNSMASQ))
    assert (out.returncode, out.stdout) == (0, "")


@pytest.mark.parametrize(
    ("uci_change", "expect"),
    [
        ({"nextdns.main.config": ""}, "resolver profile: missing"),
        ({"nextdns.main.report_client_info": "0"}, "resolver report_client_info: is not 1"),
        ({"nextdns.main.enabled": "0"}, "resolver enabled: is not 1"),
        ({"nextdns.main.setup_router": "0"}, "resolver setup_router: is not 1"),
    ],
)
def test_resolver_options_that_drift_are_named(tmp_path, uci_change, expect) -> None:
    env = _router(tmp_path, {**GOOD_UCI, **uci_change}, GOOD_DNSMASQ)
    out = run("resolver_drift", env)
    assert out.returncode == 1
    assert expect in out.stdout.splitlines()
    assert "fixtureprofile" not in out.stdout


def test_a_second_dnsmasq_upstream_is_drift(tmp_path: Path) -> None:
    env = _router(tmp_path, GOOD_UCI, GOOD_DNSMASQ + "server=127.0.0.1#5453\n")
    out = run("resolver_drift", env)
    assert out.returncode == 1
    assert "dnsmasq: second upstream 127.0.0.1#5453" in out.stdout


def test_a_second_upstream_set_through_uci_is_drift(tmp_path: Path) -> None:
    env = _router(tmp_path, {**GOOD_UCI, "dhcp.@dnsmasq[0].server": "192.0.2.1"}, GOOD_DNSMASQ)
    assert "dnsmasq: second upstream 192.0.2.1" in run("resolver_drift", env).stdout


def test_dnsmasq_without_add_mac_is_drift(tmp_path: Path) -> None:
    env = _router(tmp_path, GOOD_UCI, "no-resolv\nserver=127.0.0.1#5342\n")
    out = run("resolver_drift", env)
    assert out.stdout.splitlines() == ["dnsmasq: add-mac is off, so clients are not named"]


def test_dnsmasq_that_does_not_use_the_client_is_drift(tmp_path: Path) -> None:
    out = run("resolver_drift", _router(tmp_path, GOOD_UCI, "no-resolv\nadd-mac\n"))
    assert "dnsmasq: forwards nowhere, the resolver client is not its upstream" in out.stdout


# --------------------------------------------------------- wiring in the repo
def _kept(path: str) -> bool:
    entries = [ln.strip() for ln in KEEP.read_text().splitlines() if ln.strip()]
    entries = [e for e in entries if not e.startswith("#")]
    return any(path == e or (e.endswith("/") and path.startswith(e)) for e in entries)


@pytest.mark.parametrize(
    "path",
    [
        "/etc/dropbear/authorized_keys",
        "/etc/config/nextdns",
        "/etc/zippie/ssh-key-comments",
        "/etc/zippie/identity-check.sh",
    ],
)
def test_the_keep_list_carries_the_login_keys_and_the_resolver_config(path: str) -> None:
    assert _kept(path), path


def test_the_helper_and_the_key_record_are_what_the_deploy_installs() -> None:
    deploy = DEPLOY.read_text()
    assert "identity-check.sh" in deploy
    assert "/etc/zippie/ssh-key-comments" in deploy
    assert "/etc/dropbear/authorized_keys" in deploy


def _staged(tmp_path: Path) -> Path:
    live = tmp_path / "authorized_keys"
    live.write_text(key("old") + "\n")
    Path(f"{live}.new").write_text(key("new") + "\n")
    return live


def test_an_unconfirmed_key_swap_puts_the_previous_file_back(tmp_path: Path) -> None:
    live = _staged(tmp_path)
    assert run(f"keys_swap {live} 1").returncode == 0
    assert live.read_text() == key("new") + "\n"
    deadline = time.monotonic() + 10
    while live.read_text() != key("old") + "\n" and time.monotonic() < deadline:
        time.sleep(0.05)
    assert live.read_text() == key("old") + "\n"
    assert run(f"keys_confirm {live}").returncode != 0


def test_a_confirmed_key_swap_stays_after_the_timer(tmp_path: Path) -> None:
    live = _staged(tmp_path)
    assert run(f"keys_swap {live} 1; keys_confirm {live}; echo ok").stdout == "ok\n"
    time.sleep(1.5)
    assert live.read_text() == key("new") + "\n"
    assert sorted(p.name for p in tmp_path.iterdir()) == ["authorized_keys"]


def test_a_swap_with_nothing_staged_leaves_the_live_file(tmp_path: Path) -> None:
    live = _staged(tmp_path)
    Path(f"{live}.new").unlink()
    assert run(f"keys_swap {live} 1").returncode != 0
    assert live.read_text() == key("old") + "\n"


def test_the_deploy_confirms_the_keys_over_a_new_connection() -> None:
    deploy = DEPLOY.read_text()
    swap = deploy.index("keys_swap /etc/dropbear/authorized_keys")
    confirm = deploy.index("keys_confirm /etc/dropbear/authorized_keys")
    assert "ControlPath=none" in deploy[swap:confirm]
    assert confirm < deploy.index("cat > /etc/zippie/ssh-key-comments")


def test_the_deploy_refuses_to_finish_without_a_profile_or_a_key_set() -> None:
    deploy = DEPLOY.read_text()
    assert "no resolver profile" in deploy
    assert "no ssh key set" in deploy
    assert "NEXTDNS_PROFILE" in deploy


def test_first_boot_refuses_instead_of_falling_back_to_the_package_default() -> None:
    text = FIRST_BOOT.read_text()
    assert "stays on the package default" not in text
    assert "NEXTDNS_PROFILE is required" in text


def test_the_drift_check_sources_the_helper_before_its_token_gate() -> None:
    text = DRIFT.read_text()
    assert "identity-check.sh" in text
    assert text.index("resolver_drift") < text.index("token absent")
    assert 'exit "$identity_rc"' in text


def _drift_check(tmp_path: Path, have: list[str], want: list[str], uci, dnsmasq):
    persist = tmp_path / "persist"
    persist.mkdir()
    (persist / "identity-check.sh").write_text(HELPER.read_text())
    (persist / "ssh-key-comments").write_text("".join(c + "\n" for c in want))
    auth = tmp_path / "authorized_keys"
    auth.write_text("".join(key(c) + "\n" for c in have))
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "logger").write_text("#!/bin/sh\nexit 0\n")
    (bin_dir / "logger").chmod(0o755)
    env = _router(tmp_path, uci, dnsmasq)
    env.update(
        ZIPPIE_WATCHDOG_PERSIST_DIR=str(persist),
        ZIPPIE_AUTHORIZED_KEYS=str(auth),
        PATH=f"{bin_dir}:/usr/bin:/bin",
    )
    return subprocess.run(["sh", str(DRIFT)], capture_output=True, text=True, env=env, check=False)


def test_drift_check_exits_zero_with_no_token_when_identity_is_as_wanted(tmp_path: Path) -> None:
    out = _drift_check(tmp_path, ["fx-one"], ["fx-one"], GOOD_UCI, GOOD_DNSMASQ)
    assert out.returncode == 0, out.stdout


def test_drift_check_reports_a_missing_key_and_a_dead_profile_without_a_token(tmp_path: Path):
    out = _drift_check(
        tmp_path,
        ["fx-one"],
        ["fx-one", "fx-two"],
        {**GOOD_UCI, "nextdns.main.report_client_info": "0"},
        GOOD_DNSMASQ + "server=127.0.0.1#5453\n",
    )
    assert out.returncode == 2
    for line in (
        "ssh key missing: fx-two",
        "resolver report_client_info: is not 1",
        "dnsmasq: second upstream 127.0.0.1#5453",
    ):
        assert line in out.stdout
    assert "fixtureprofile" not in out.stdout
