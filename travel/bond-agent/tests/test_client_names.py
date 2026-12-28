"""The router's friendly client names reach the resolver client.

The resolver client names clients only from the dnsmasq lease file, so a device
that sends no DHCP hostname leases as "*" and reports with no name, while the
panel's alias for it sits in the gl-client config the client never reads.
travel/gl-mt3000/client-names.sh mirrors each alias into a dhcp host section
named zname_<mac>. These tests run the real script against a stateful fake
uci. Every MAC and name here is made up: the real ones are estate topology and
never go in this public repository.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
SCRIPT = ROOT / "travel" / "gl-mt3000" / "client-names.sh"
HELPER = ROOT / "travel" / "gl-mt3000" / "identity-check.sh"
DEPLOY = ROOT / "scripts" / "deploy-openwrt.sh"
DRIFT = ROOT / "travel" / "gl-mt3000" / "drift-check.sh"
KEEP = ROOT / "travel" / "gl-mt3000" / "zippie.keep"

FAKE_UCI = r"""#!/usr/bin/env python3
import json, os, sys
state_path = os.environ["FAKE_UCI_STATE"]
log_path = os.environ["FAKE_UCI_LOG"]
state = json.load(open(state_path))
args = [a for a in sys.argv[1:] if a != "-q"]
def log(line):
    open(log_path, "a").write(line + "\n")
def save():
    json.dump(state, open(state_path, "w"))
cmd = args[0]
if cmd == "get":
    key = args[1]
    if key in state:
        print(state[key]); sys.exit(0)
    sys.exit(1)
if cmd == "set":
    key, value = args[1].split("=", 1)
    state[key] = value; save(); log("set " + key); sys.exit(0)
if cmd == "delete":
    key = args[1]
    for k in [k for k in state if k == key or k.startswith(key + ".")]:
        del state[k]
    save(); log("delete " + key); sys.exit(0)
if cmd == "commit":
    log("commit " + args[1]); sys.exit(0)
if cmd == "show":
    for k, v in sorted(state.items()):
        if k.split(".")[0] != args[1]:
            continue
        top = k.count(".") == 1
        print(f"{k}={v}" if top else f"{k}='{v}'")
    sys.exit(0)
sys.exit(1)
"""


def mac(n: int) -> str:
    """A MAC from the block reserved for documentation (RFC 7042)."""
    return ":".join(["00", "00", "5e", "00", "53", f"{n:02x}"])


class Router:
    def __init__(self, tmp_path: Path) -> None:
        self.dir = tmp_path
        self.state_file = tmp_path / "state.json"
        self.log = tmp_path / "uci.log"
        self.reloads = tmp_path / "reloads"
        self.leases = tmp_path / "dhcp.leases"
        self.state: dict[str, str] = {}
        bin_dir = tmp_path / "bin"
        bin_dir.mkdir()
        (bin_dir / "uci").write_text(FAKE_UCI)
        (bin_dir / "uci").chmod(0o755)
        (bin_dir / "logger").write_text("#!/bin/sh\nexit 0\n")
        (bin_dir / "logger").chmod(0o755)
        init = tmp_path / "dnsmasq-init"
        init.write_text(f'#!/bin/sh\necho "$1" >> {self.reloads}\n')
        init.chmod(0o755)
        self.env = {
            "PATH": f"{bin_dir}:/usr/bin:/bin",
            "FAKE_UCI_STATE": str(self.state_file),
            "FAKE_UCI_LOG": str(self.log),
            "ZIPPIE_DNSMASQ_INIT": str(init),
            "ZIPPIE_LEASES": str(self.leases),
        }
        self.save()

    def save(self) -> None:
        self.state_file.write_text(json.dumps(self.state))

    def clients(self, *pairs: tuple[str, str]) -> None:
        for k in [k for k in self.state if k.startswith("gl-client.")]:
            del self.state[k]
        for i, (mac, alias) in enumerate(pairs):
            self.state[f"gl-client.@client[{i}]"] = "client"
            self.state[f"gl-client.@client[{i}].mac"] = mac
            if alias:
                self.state[f"gl-client.@client[{i}].alias"] = alias
        self.save()

    def run(self) -> subprocess.CompletedProcess[str]:
        self.log.write_text("")
        self.reloads.write_text("")
        out = subprocess.run(
            ["sh", str(SCRIPT)], capture_output=True, text=True, env=self.env, check=False
        )
        self.state = json.loads(self.state_file.read_text())
        return out

    def hosts(self) -> dict[str, tuple[str, str]]:
        found = {}
        for key in self.state:
            if key.startswith("dhcp.zname_") and key.count(".") == 1:
                found[key.split(".")[1]] = (
                    self.state[key + ".mac"],
                    self.state[key + ".name"],
                )
        return found

    def reload_count(self) -> int:
        return len([ln for ln in self.reloads.read_text().splitlines() if ln])


@pytest.fixture
def router(tmp_path: Path) -> Router:
    return Router(tmp_path)


def test_script_parses() -> None:
    subprocess.run(["sh", "-n", str(SCRIPT)], check=True)


def test_an_alias_becomes_a_host_section_without_a_fixed_ip(router: Router) -> None:
    router.clients((mac(1).upper(), "Fixture Console"))
    assert router.run().returncode == 0
    assert router.hosts() == {"zname_00005e005301": (mac(1), "fixture-console")}
    assert not [k for k in router.state if k.endswith(".ip")]
    assert router.reload_count() == 1
    assert "commit dhcp" in router.log.read_text()


@pytest.mark.parametrize(
    ("alias", "name"),
    [
        ("  Fixture's  Phone!! ", "fixture-s-phone"),
        ("UPPER_lower 9", "upper-lower-9"),
        ("---edge---", "edge"),
        ("x" * 80, "x" * 55),
        ("a" * 54 + "-bbbb", "a" * 54),
    ],
)
def test_aliases_are_sanitized_to_a_host_name(router: Router, alias: str, name: str) -> None:
    router.clients((mac(2), alias))
    router.run()
    assert list(router.hosts().values()) == [(mac(2), name)]


def test_a_duplicate_name_gets_the_macs_last_two_octets(router: Router) -> None:
    router.clients(
        (mac(1), "Fixture TV"),
        (mac(11), "fixture  tv"),
    )
    router.run()
    assert sorted(n for _, n in router.hosts().values()) == ["fixture-tv", "fixture-tv-530b"]


def test_a_client_without_a_mac_does_not_hide_later_aliases(router: Router) -> None:
    router.clients((mac(1), "first"), (mac(2), "second"))
    del router.state["gl-client.@client[0].mac"]
    router.save()
    assert router.run().returncode == 0
    assert [n for _, n in router.hosts().values()] == ["second"]


@pytest.mark.parametrize(
    "bad", ["not-a-mac", "aa:bb:cc:00:00", "aa:bb:cc:00:00:0g", "aa-bb-cc-00-00-01", ""]
)
def test_a_bad_mac_is_skipped(router: Router, bad: str) -> None:
    router.clients((mac(3), "Fixture Good"), (bad, "Fixture Bad"))
    assert router.run().returncode == 0
    assert list(router.hosts().values()) == [(mac(3), "fixture-good")]


@pytest.mark.parametrize("alias", ["", "   ", "!!!"])
def test_an_empty_alias_is_skipped(router: Router, alias: str) -> None:
    router.clients((mac(4), alias))
    router.run()
    assert router.hosts() == {}
    assert router.reload_count() == 0


def test_nothing_changed_means_no_commit_and_no_reload(router: Router) -> None:
    router.clients((mac(1), "Fixture Console"))
    router.run()
    assert router.run().returncode == 0
    assert router.reload_count() == 0
    assert "commit" not in router.log.read_text()


def test_a_renamed_alias_updates_the_section_and_reloads(router: Router) -> None:
    router.clients((mac(1), "Fixture Console"))
    router.run()
    router.clients((mac(1), "Fixture Study"))
    router.run()
    assert list(router.hosts().values()) == [(mac(1), "fixture-study")]
    assert router.reload_count() == 1


def test_a_stale_owned_section_is_removed_when_the_alias_goes(router: Router) -> None:
    router.clients((mac(1), "Fixture One"), (mac(2), "Fixture Two"))
    router.run()
    router.clients((mac(2), "Fixture Two"))
    router.run()
    assert list(router.hosts()) == ["zname_00005e005302"]
    assert not [k for k in router.state if "zname_00005e005301" in k]
    assert router.reload_count() == 1


def test_a_host_section_it_does_not_own_is_never_touched(router: Router) -> None:
    router.state.update(
        {
            "dhcp.lease_pin": "host",
            "dhcp.lease_pin.mac": mac(9),
            "dhcp.lease_pin.name": "hand-made",
            "dhcp.lease_pin.ip": "192.0.2.50",
        }
    )
    router.save()
    router.clients((mac(1), "Fixture One"))
    router.run()
    router.clients()
    router.run()
    assert router.state["dhcp.lease_pin.name"] == "hand-made"
    assert router.state["dhcp.lease_pin.ip"] == "192.0.2.50"
    assert router.hosts() == {}


def test_a_client_section_without_a_mac_does_not_hide_later_aliases(router: Router) -> None:
    router.clients((mac(1), "Fixture One"), ("", "Fixture No Mac"))
    del router.state["gl-client.@client[1].mac"]
    router.state["gl-client.@client[2]"] = "client"
    router.state["gl-client.@client[2].mac"] = mac(3)
    router.state["gl-client.@client[2].alias"] = "Fixture Three"
    router.save()
    router.run()
    assert sorted(m for m, _ in router.hosts().values()) == [
        mac(1),
        mac(3),
    ]


def test_an_uppercase_mac_does_not_make_a_second_section_on_every_run(router: Router) -> None:
    router.clients((mac(1).upper(), "Fixture Console"))
    router.run()
    router.run()
    assert router.reload_count() == 0
    assert len(router.hosts()) == 1


# ------------------------------------------------ the lease check and drift
def _helper(router: Router, script: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["sh", "-c", f". {HELPER}; {script}"],
        capture_output=True,
        text=True,
        env=router.env,
        check=False,
    )


def test_an_aliased_mac_whose_lease_reads_star_is_drift(router: Router) -> None:
    router.clients((mac(1), "Fixture Console"), (mac(2), "Fixture Two"))
    router.leases.write_text(
        f"1900000000 {mac(1)} 192.0.2.11 * {mac(0)}:01\n"
        f"1900000000 {mac(2)} 192.0.2.12 fixture-two *\n"
        f"1900000000 {mac(119)} 192.0.2.13 * *\n"
    )
    out = _helper(router, "client_names_drift")
    assert out.returncode == 1
    assert out.stdout.splitlines() == ["client names: lease for aliased mac ending 53:01 reads *"]
    assert mac(1) not in out.stdout


def test_named_leases_and_unleased_aliases_are_not_drift(router: Router) -> None:
    router.clients((mac(1), "Fixture Console"), (mac(2), "Fixture Two"))
    router.leases.write_text(f"1900000000 {mac(1).upper()} 192.0.2.11 fixture-console *\n")
    out = _helper(router, "client_names_drift")
    assert (out.returncode, out.stdout) == (0, "")


def test_a_macless_section_does_not_hide_a_later_star_lease(router: Router) -> None:
    router.clients((mac(1), "Fixture One"), (mac(2), "Fixture Two"))
    del router.state["gl-client.@client[0].mac"]
    router.save()
    router.leases.write_text(f"1900000000 {mac(2)} 192.0.2.12 * *\n")
    assert _helper(router, "client_names_drift").returncode == 1


def test_a_client_without_an_alias_may_lease_as_star(router: Router) -> None:
    router.clients((mac(5), ""))
    router.leases.write_text(f"1900000000 {mac(5)} 192.0.2.15 * *\n")
    assert _helper(router, "client_names_drift").returncode == 0


def test_the_drift_check_reports_a_star_lease_without_a_token(tmp_path: Path) -> None:
    router = Router(tmp_path)
    router.clients((mac(1), "Fixture Console"))
    router.leases.write_text(f"1900000000 {mac(1)} 192.0.2.11 * *\n")
    persist = tmp_path / "persist"
    persist.mkdir()
    (persist / "identity-check.sh").write_text(HELPER.read_text())
    (persist / "ssh-key-comments").write_text("")
    auth = tmp_path / "ak"
    auth.write_text("")
    out = subprocess.run(
        ["sh", str(DRIFT)],
        capture_output=True,
        text=True,
        env={
            **router.env,
            "ZIPPIE_WATCHDOG_PERSIST_DIR": str(persist),
            "ZIPPIE_AUTHORIZED_KEYS": str(auth),
        },
        check=False,
    )
    assert out.returncode == 2
    assert "client names: lease for aliased mac ending 53:01 reads *" in out.stdout


# --------------------------------------------------------- wiring in the repo
def test_the_keep_list_carries_the_aliases_and_the_script() -> None:
    kept = [ln.strip() for ln in KEEP.read_text().splitlines() if ln.strip()]
    assert "/etc/config/gl-client" in kept
    assert "/usr/bin/zippie-client-names" in kept


def test_the_deploy_installs_schedules_runs_and_verifies_the_script() -> None:
    deploy = DEPLOY.read_text()
    assert "travel/gl-mt3000/client-names.sh" in deploy
    assert "/usr/bin/zippie-client-names" in deploy
    assert "*/10 * * * * /usr/bin/zippie-client-names" in deploy
    assert "client_names_drift" in deploy


def test_the_deploy_hashes_its_own_files_only_through_the_portable_helper() -> None:
    """A Mac has no md5sum. A bare call on the machine that runs the deploy
    gives an empty hash there, and the deploy stops after the rollback is armed.
    What stands behind ssh_run runs on the router, which has md5sum."""
    helper, _, rest = DEPLOY.read_text().partition("md5_of() {")
    body, _, after = rest.partition("\n}\n")
    assert "md5 -q" in body
    bare = [
        line.strip()
        for line in (helper + after).splitlines()
        if not line.lstrip().startswith("#") and "md5sum" in line.split("ssh_run", 1)[0]
    ]
    assert bare == []
