"""The router keeps its resolver names and its key set through a flash.

These run the real shell helper (travel/gl-mt3000/identity-check.sh) over
fixture keys and a fake `uci`. The keys are made-up strings with made-up
comments: the real key set and the profile id come from a secret source at
deploy time and are never in this public repository.
"""

from __future__ import annotations

import os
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
INIT = ROOT / "travel" / "gl-mt3000" / "zippie.init"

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


def test_a_duplicated_key_still_counts_as_drift(tmp_path: Path) -> None:
    """Nothing is missing or extra by name, so ssh_keys_drift prints nothing."""
    exp, auth = _keys(tmp_path, ["fx-one", "fx-one"], ["fx-one"])
    assert run(f"ssh_keys_drift {exp} {auth}").returncode == 1
    assert run(f"ssh_keys_drift_count {exp} {auth}").stdout.strip() == "1"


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


def test_a_boot_undoes_a_swap_whose_timer_died_with_the_power(tmp_path: Path) -> None:
    live = _staged(tmp_path)
    live.with_name("authorized_keys.prev").write_text(live.read_text())
    live.with_name("authorized_keys.armed").touch()
    live.with_name("authorized_keys.new").replace(live)

    boot = subprocess.run(
        ["sh", "-c", f'crontab() {{ return 1; }}; . "{INIT}"; start() {{ :; }}; boot'],
        env={
            **os.environ,
            "ZIPPIE_IDENTITY_CHECK": str(HELPER),
            "ZIPPIE_AUTHORIZED_KEYS": str(live),
        },
        capture_output=True,
        text=True,
        check=False,
    )

    assert boot.returncode == 0, boot.stderr
    assert live.read_text() == key("old") + "\n"
    assert sorted(p.name for p in tmp_path.iterdir()) == ["authorized_keys"]


def test_an_empty_copy_never_replaces_the_login_file(tmp_path: Path) -> None:
    live = _staged(tmp_path)
    live.with_name("authorized_keys.prev").touch()
    live.with_name("authorized_keys.armed").touch()
    assert run(f"keys_undo {live}").returncode == 0
    assert live.read_text() == key("old") + "\n"


def test_a_boot_leaves_a_confirmed_key_set_alone(tmp_path: Path) -> None:
    live = _staged(tmp_path)
    assert run(f"keys_swap {live} 1; keys_confirm {live}; keys_undo {live}").returncode == 0
    assert live.read_text() == key("new") + "\n"


def test_a_second_swap_falls_back_to_the_last_confirmed_keys(tmp_path: Path) -> None:
    live = _staged(tmp_path)
    assert run(f"keys_swap {live} 1").returncode == 0
    Path(f"{live}.new").write_text(key("third") + "\n")
    assert run(f"keys_swap {live} 1").returncode == 0
    assert live.read_text() == key("third") + "\n"
    deadline = time.monotonic() + 10
    while live.read_text() != key("old") + "\n" and time.monotonic() < deadline:
        time.sleep(0.05)
    assert live.read_text() == key("old") + "\n"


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


# ----------------------------------------- the deploy's own key and profile code
# These run the real blocks of scripts/deploy-openwrt.sh in bash. `ssh_run` is a
# local shell whose /etc is a directory of the test's, so what the "router" ends
# up holding can be read back.
PREFLIGHT_START = 'say "checking the login keys and the resolver profile"'
ARMING = 'say "arming the rollback"'
KEYS_START = 'say "ssh login keys"'
KEYS_END = 'say "resolver client: profile'

HARNESS = r"""
set -euo pipefail
say() { echo "== $*"; }
die() { printf 'FAILED: %s\n' "$*" >&2; exit 1; }
HOST=router.invalid
ssh_run() {
  if [[ "$1" == "sh -s" ]]; then
    sed "s#/etc/#${FAKE}/etc/#g" | sh -s
  else
    sh -c "$(printf '%s' "$1" | sed "s#/etc/#${FAKE}/etc/#g")"
  fi
}
IDENTITY_LIB="${REPO_ROOT}/travel/gl-mt3000/identity-check.sh"
"""


class Box:
    """A made-up router: a directory standing in for /etc, and a fake uci."""

    def __init__(self, tmp_path: Path) -> None:
        self.root = tmp_path / "box"
        self.live = self.root / "etc" / "dropbear" / "authorized_keys"
        self.record = self.root / "etc" / "zippie" / "ssh-key-comments"
        self.live.parent.mkdir(parents=True)
        self.record.parent.mkdir(parents=True)
        (self.record.parent / "identity-check.sh").write_text(HELPER.read_text())
        self.bin = tmp_path / "boxbin"
        self.bin.mkdir()
        self.resolver(GOOD_UCI, GOOD_DNSMASQ)

    def resolver(self, uci: dict[str, str], dnsmasq: str) -> None:
        self.env = _router(self.bin, uci, dnsmasq)

    def profile(self, value: str) -> None:
        self.resolver({**GOOD_UCI, "nextdns.main.config": value}, GOOD_DNSMASQ)

    def files(self) -> dict[str, str]:
        return {str(p): p.read_text() for p in self.root.rglob("*") if p.is_file()}

    def deploy(self, start: str, end: str, before: str = "", after: str = "", **env: str):
        text = DEPLOY.read_text()
        block = text[text.index(start) : text.index(end, text.index(start))]
        return subprocess.run(
            ["bash", "-c", HARNESS + before + block + after],
            capture_output=True,
            text=True,
            check=False,
            env={
                "PATH": f"{self.bin}:/usr/bin:/bin",
                "FAKE": str(self.root),
                "REPO_ROOT": str(ROOT),
                "SSH_KEYS_FILE": "",
                **self.env,
                **env,
            },
        )

    def preflight(self, **env: str):
        return self.deploy(PREFLIGHT_START, "ROLLBACK_MIN=", **env)


@pytest.fixture()
def box(tmp_path: Path) -> Box:
    b = Box(tmp_path)
    b.live.write_text(f"{key('fx-one')}\n{key('fx-two')}\n")
    return b


def _refused_untouched(box: Box, reason: str, **env: str) -> None:
    before = box.files()
    out = box.preflight(**env)
    assert out.returncode == 1, out.stdout
    assert reason in out.stderr
    assert "NOTHING was sent" in out.stderr
    assert box.files() == before


def test_every_key_and_profile_refusal_comes_before_the_rollback_is_armed() -> None:
    deploy = DEPLOY.read_text()
    arming = deploy.index(ARMING)
    assert deploy.index(PREFLIGHT_START) < arming
    for refusal in (
        "no resolver profile",
        "is not a plain profile id",
        "key_set_problem",
        "the login keys on the router are not the set it records",
        "dnsmasq already has another upstream",
        "the resolver is already not as wanted",
    ):
        assert refusal in deploy[:arming], refusal
        assert refusal not in deploy[arming:], refusal


def test_a_router_with_a_recorded_set_and_a_profile_passes_the_checks(box: Box) -> None:
    box.record.write_text("fx-one\nfx-two\n")
    before = box.files()
    out = box.preflight()
    assert out.returncode == 0, out.stderr
    assert box.files() == before


@pytest.mark.parametrize(
    ("content", "reason"),
    [(None, "is missing"), ("# nothing\n", "holds no keys"), (key(None) + "\n", "invalid line 1")],
)
def test_a_bad_supplied_key_file_refuses(box: Box, tmp_path: Path, content, reason) -> None:
    supplied = tmp_path / "supplied"
    if content is not None:
        supplied.write_text(content)
    _refused_untouched(box, reason, SSH_KEYS_FILE=str(supplied))


@pytest.mark.parametrize(
    ("content", "reason"),
    [(None, "is missing"), ("", "holds no keys"), (f"{key('fx')}\nnot a key\n", "invalid line 2")],
)
def test_a_live_file_that_cannot_be_adopted_refuses(box: Box, content, reason) -> None:
    if content is None:
        box.live.unlink()
    else:
        box.live.write_text(content)
    _refused_untouched(box, reason)


def test_live_keys_that_left_the_recorded_set_refuse_without_naming_a_key(box: Box) -> None:
    box.record.write_text("fx-one\nfx-gone\n")
    _refused_untouched(box, "the login keys on the router are not the set it records")
    out = box.preflight()
    assert "fx-" not in out.stdout + out.stderr


def test_no_profile_anywhere_refuses(box: Box) -> None:
    box.profile("")
    _refused_untouched(box, "no resolver profile")


@pytest.mark.parametrize("profile", ["two words", "abc;reboot"])
def test_a_misshapen_profile_refuses_without_printing_it(box: Box, profile: str) -> None:
    _refused_untouched(box, "is not a plain profile id", NEXTDNS_PROFILE=profile)
    box.profile(profile)
    _refused_untouched(box, "is not a plain profile id")
    assert profile not in box.preflight().stderr


# The router as read on 2026-12-22: the resolver client on 5342, and a second
# proxy on 5453 that the deploy does not remove. It used to find out after the
# restart, with the rollback armed.
@pytest.mark.parametrize(
    ("uci", "dnsmasq", "port"),
    [
        ({"dhcp.@dnsmasq[0].server": "127.0.0.1#5342 127.0.0.1#5453"}, "", "5453"),
        ({}, "server=127.0.0.1#5453\n", "5453"),
        ({"dhcp.@dnsmasq[0].server": "192.0.2.1"}, "", "53"),
    ],
    ids=["in uci", "in a drop-in", "no port given"],
)
# With an option still to set, the client restarts. That does not remove it either.
@pytest.mark.parametrize("reporting", ["1", "0"])
def test_a_second_upstream_refuses_and_names_only_its_port(box, uci, dnsmasq, port, reporting):
    options = {**GOOD_UCI, "nextdns.main.report_client_info": reporting}
    box.resolver({**options, **uci}, GOOD_DNSMASQ + dnsmasq)
    _refused_untouched(box, f"dnsmasq already has another upstream (port {port})")
    assert "192.0.2.1" not in box.preflight().stderr


def test_drift_the_deploy_would_not_fix_refuses(box: Box) -> None:
    """Every option is already set, so the client is not restarted and add-mac stays off."""
    box.resolver(GOOD_UCI, "no-resolv\nserver=127.0.0.1#5342\n")
    _refused_untouched(box, "add-mac is off")


@pytest.mark.parametrize("option", ["enabled", "setup_router", "report_client_info"])
def test_drift_the_client_restart_can_fix_does_not_refuse(box: Box, option: str) -> None:
    """A fresh router: the deploy sets the option, and the client then configures dnsmasq."""
    box.resolver({**GOOD_UCI, f"nextdns.main.{option}": "0"}, "")
    out = box.preflight()
    assert out.returncode == 0, out.stderr


def test_a_new_profile_restarts_the_client_so_missing_wiring_does_not_refuse(box: Box) -> None:
    box.resolver(GOOD_UCI, "")
    assert box.preflight(NEXTDNS_PROFILE="anotherprofile").returncode == 0


NO_WAIT = "sleep() { :; }\n"


def test_resolver_drift_that_appears_after_the_restart_still_fails(box: Box) -> None:
    stub = "remote_idc() { echo 'dnsmasq: second upstream 192.0.2.1#5453'; return 1; }\n"
    out = box.deploy('resolver_drift=""', "# CLIENT NAMES.", before=NO_WAIT + stub)
    assert out.returncode == 1
    assert "the resolver is not as wanted" in out.stderr
    assert "second upstream on port 5453" in out.stderr
    assert "192.0.2.1" not in out.stderr


def test_a_resolver_check_that_cannot_run_fails_and_is_not_read_as_healthy(box: Box) -> None:
    """A dropped connection prints nothing, and so does a resolver as wanted."""
    stub = "remote_idc() { return 255; }\n"
    out = box.deploy('resolver_drift=""', "# CLIENT NAMES.", before=NO_WAIT + stub)
    assert out.returncode == 1
    assert "could not check the resolver" in out.stderr
    assert "profile set" not in out.stdout


def test_a_client_name_check_that_cannot_run_does_not_claim_every_client_is_named(box) -> None:
    before = NO_WAIT + "remote_idc() { return 255; }\n"
    out = box.deploy('names_drift=""', "# Web root guard", before=before)
    assert out.returncode == 0, out.stderr
    assert "could not be checked" in out.stdout
    assert "no aliased client" not in out.stdout


@pytest.mark.parametrize("leases", [0, 2])
def test_an_unnamed_lease_is_a_warning_at_the_end_not_a_failure(box: Box, leases: int) -> None:
    line = "client names: lease for aliased mac ending aa:bb reads *"
    body = f"printf '%s\\n' {' '.join([repr(line)] * leases)}; return 1" if leases else "return 0"
    text = DEPLOY.read_text()
    last = text[text.index('say "deployed and verified"') :]
    before = NO_WAIT + f"LOCAL_FP=fp COMMIT=abc STAMP=stamp\nremote_idc() {{ {body}; }}\n"
    out = box.deploy('names_drift=""', "# Web root guard", before=before, after=last)
    assert out.returncode == 0, out.stderr
    ending = out.stdout[out.stdout.index("== deployed and verified") :]
    assert (f"WARNING: {leases} aliased client(s)" in ending) is bool(leases)
    assert "aa:bb" not in out.stdout + out.stderr


def test_with_no_set_given_or_recorded_the_live_one_is_adopted(box: Box) -> None:
    live, inode = box.live.read_text(), box.live.stat().st_ino
    checked = box.preflight()
    assert checked.returncode == 0, checked.stderr
    assert not box.record.exists(), "the check itself must change nothing"

    out = box.deploy(KEYS_START, KEYS_END, before="KEYS_MODE=adopt\n" + _remote_idc())
    assert out.returncode == 0, out.stderr
    assert box.record.read_text() == "fx-one\nfx-two\n"
    assert (box.live.read_text(), box.live.stat().st_ino) == (live, inode)
    assert sorted(p.name for p in box.live.parent.iterdir()) == ["authorized_keys"]
    assert "WARNING" in out.stdout and "adopted" in out.stdout
    assert "fx-" not in out.stdout + out.stderr, "a key comment names a machine"


def _remote_idc() -> str:
    line = next(ln for ln in DEPLOY.read_text().splitlines() if ln.startswith("remote_idc()"))
    return line + "\n"


def test_adopting_an_invalid_live_file_records_nothing(box: Box) -> None:
    box.live.write_text("not a key\n")
    out = run(f"keys_adopt {box.live} {box.record}")
    assert out.returncode != 0
    assert not box.record.exists()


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
