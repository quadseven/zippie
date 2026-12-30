"""A second deploy of what the router already runs changes nothing (#170).

An install restarts the bond, so repeating one must not cost anybody their
internet. The whole of `scripts/deploy-openwrt.sh` runs here, from a copy of the
repo with one commit. `ssh` is a stand-in: it maps the router's paths into a
folder and runs the command there. It refuses the first write of an install, so a
run that decides to install stops at "arming the rollback".
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[3]
LIB = "scripts/lib/already-installed.sh"
CONFIG = "/etc/zippie/zippie.toml"
NOTHING_TO_DO = "nothing to install"
INSTALLING = "== arming the rollback"

FAKE_SSH = r"""#!{python}
import os, re, subprocess, sys

root = {root!r}
command = sys.argv[-1]


def here(text):
    return re.sub(
        r"(?<![\w./])/(?=(?:etc|opt|www|lib|tmp)/|usr/bin/zippie|usr/lib/sqm)", root + "/", text
    )


with open({log!r}, "a") as log:
    log.write(command + "\n")
if command.startswith("mkdir -p /etc/zippie /etc/zippie/state"):
    sys.exit("the stand-in router takes no install")
stdin = here(sys.stdin.read()) if command == "sh -s" else ""
env = dict(os.environ, PATH={stubs!r} + ":" + os.environ["PATH"])
done = subprocess.run(
    ["sh", "-c", here(command)], input=stdin, text=True, env=env, stdout=subprocess.PIPE
)
print(done.stdout.replace(root, ""), end="")
sys.exit(done.returncode)
"""

UCI = {
    "nextdns.main.config": "abc123",
    "nextdns.main.enabled": "1",
    "nextdns.main.setup_router": "1",
    "nextdns.main.report_client_info": "1",
    "dhcp.@dnsmasq[0].server": "127.0.0.1#5342",
    "dhcp.@dnsmasq[0].addmac": "standard",
    "dhcp.@dnsmasq[0].noresolv": "1",
    "wireless.mt798111": "wifi-device",
    "wireless.mt798111.random_bssid": "0",
    "sqm.pbz0": "queue",
    "sqm.pbz0.script": "zippie_bond.qos",
}

SCRIPT = (REPO / "scripts/deploy-openwrt.sh").read_text()
CRON_LIST = re.search(r"^CRON_OURS=.*?^}$", SCRIPT, re.M | re.S)[0]
OURS = subprocess.run(
    ["bash", "-c", CRON_LIST + "\ncron_lines"], check=True, capture_output=True, text=True
).stdout
THEIRS = "0 5 * * * /usr/bin/somebody-elses-job\n"
CRONTAB = THEIRS + OURS
WATCHDOG = "* * * * * /etc/zippie/watchdog.sh"


def executable(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    path.chmod(0o755)


class Bench:
    """A copy of the repo, and a router that holds exactly what it deploys."""

    def __init__(self, tmp: Path):
        self.repo, self.root = tmp / "repo", tmp / "router"
        self.log, self.stubs, self.local = tmp / "ssh.log", tmp / "stubs", tmp / "bin"
        skip = shutil.ignore_patterns("__pycache__", ".venv", "tests", "mobile")
        for part in ("scripts", "travel/bond-agent/zippie", "travel/gl-mt3000"):
            shutil.copytree(REPO / part, self.repo / part, ignore=skip)
        (self.repo / "travel/datapath-go").mkdir()
        (self.repo / "travel/datapath-go/go.mod").write_text("module stand-in\n")
        self.git("init", "-q")
        self.commit()
        script = (self.repo / "scripts/deploy-openwrt.sh").read_text()
        self.helpers = re.search(r"HELPER_SCRIPTS=\(([^)]*)\)", script)[1].replace("\n", " ")
        lists = (self.repo / "travel/gl-mt3000/packages.list").read_text().splitlines()
        self.wanted = [p for p in lists if p.strip() and not p.startswith("#")]

        # A stand-in for Go: the same bytes for the same commit, like the real build.
        executable(
            self.local / "go",
            '#!/bin/sh\n[ "$1" = version ] && exit 0\n'
            'while [ "$1" != -o ]; do case "$1" in *main.commit=*) c=$1;; esac; shift; done\n'
            'echo "engine $c" > "$2"\n',
        )
        executable(
            self.local / "ssh",
            FAKE_SSH.format(
                python=sys.executable, root=str(self.root), log=str(self.log), stubs=str(self.stubs)
            ),
        )
        self.install()

    def git(self, *args: str) -> str:
        who = ["-c", "user.name=t", "-c", "user.email=t@example.com", "-c", "commit.gpgsign=false"]
        return subprocess.run(
            ["git", "-C", str(self.repo), *who, *args], check=True, capture_output=True, text=True
        ).stdout.strip()

    def commit(self) -> None:
        self.git("add", "-A")
        self.git("commit", "-q", "--allow-empty", "-m", "one")

    def file(self, path: str) -> Path:
        return self.root / path.lstrip("/")

    def put(self, src: str, dst: str) -> None:
        self.file(dst).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy(self.repo / "travel/gl-mt3000" / src, self.file(dst))
        self.file(dst).chmod(0o755)

    def install(self) -> None:
        """What a finished deploy leaves behind."""
        package = self.file("/opt/zippie-agent/zippie")
        shutil.copytree(self.repo / "travel/bond-agent/zippie", package)
        commit = self.git("rev-parse", "--short", "HEAD")
        engine = f"engine -s -w -buildid= -X main.commit={commit}\n"
        executable(package / "bin/zippie-datapath", engine)

        for name in [*self.helpers.split(), "deploy-rollback.sh", "restart-once.sh"]:
            self.put(name, f"/etc/zippie/{name}")
        for src, dst in {
            "ntp-stamp.sh": "/etc/hotplug.d/ntp/20-zippie-ntp-stamp",
            "zippie.init": "/etc/init.d/zippie",
            "zippie.wrapper": "/usr/bin/zippie",
            "zippie.keep": "/lib/upgrade/keep.d/zippie",
            "client-names.sh": "/usr/bin/zippie-client-names",
            "guest-deny.sh": "/usr/bin/zippie-guest-deny",
            "guest-deny.hotplug": "/etc/hotplug.d/net/90-zippie-guest-deny",
            "zippie_bond.qos": "/usr/lib/sqm/zippie_bond.qos",
        }.items():
            self.put(src, dst)
        self.file("/etc/rc.d").mkdir()
        self.file("/etc/rc.d/S99zippie").symlink_to("../init.d/zippie")
        (self.root / "tmp").mkdir()

        config = (self.repo / "travel/gl-mt3000/zippie.toml").read_text()
        config = config.replace("dns-e.example-home.invalid", "dns-e.realhome.net")
        config = config.replace("<server-public-key>", "A" * 43 + "=")
        config = re.sub(r"^lan_endpoints = \[.*?^\]\n", "", config, flags=re.M | re.S)
        self.file("/etc/zippie/zippie.toml").write_text(config)

        self.file("/etc/dropbear").mkdir()
        self.file("/etc/dropbear/authorized_keys").write_text("ssh-ed25519 AAAA operator\n")
        self.file("/etc/zippie/ssh-key-comments").write_text("operator\n")

        from zippie import build

        self.config_sha = hashlib.sha256(config.encode()).hexdigest()
        self.stamp(
            commit=commit,
            fingerprint=build.fingerprint(package),
            config_sha256=self.config_sha,
            engine_sha256=hashlib.sha256(engine.encode()).hexdigest(),
            rollbacks_fired=1,
        )
        self.recorded = json.loads(self.file("/etc/zippie/build.json").read_text())
        self.file("/etc/zippie/state").mkdir()
        self.file("/etc/zippie/state/deploy-rollback.fired").write_text("rehearsed\n")

        self.uci()
        self.cron(CRONTAB)
        self.packages(self.wanted)
        executable(self.stubs / "uname", "#!/bin/sh\necho aarch64\n")
        self.agent_runs(self.config_sha)

    def stamp(self, **changes) -> None:
        path = self.file("/etc/zippie/build.json")
        now = json.loads(path.read_text()) if path.exists() else {}
        path.write_text(json.dumps({**now, **changes}))

    def uci(self, **changes) -> None:
        values = {**UCI, **changes}
        lines = "".join(f"{k}={v}\n" for k, v in values.items() if v is not None)
        self.stubs.mkdir(exist_ok=True)
        (self.stubs / "uci.txt").write_text(lines)
        executable(
            self.stubs / "uci",
            f"#!{sys.executable}\nimport sys\n"
            f"d = dict(x.rstrip('\\n').split('=', 1) for x in open({str(self.stubs / 'uci.txt')!r}))\n"
            "k = sys.argv[-1]\nassert sys.argv[1:3] == ['-q', 'get'], sys.argv\n"
            "print(d[k]) if k in d else sys.exit(1)\n",
        )

    def cron(self, table: str) -> None:
        (self.stubs / "crontab.txt").write_text(table)
        executable(
            self.stubs / "crontab",
            f'#!/bin/sh\n[ "$1" = -l ] || exit 9\ncat {self.stubs / "crontab.txt"}\n',
        )

    def packages(self, names) -> None:
        (self.stubs / "opkg.txt").write_text("".join(f"{n} - 1.0\n" for n in names))
        executable(self.stubs / "opkg", f"#!/bin/sh\ncat {self.stubs / 'opkg.txt'}\n")

    def agent_runs(self, config_sha: str, config_path: str = CONFIG) -> None:
        """The status page of an agent that loaded a config with this sum."""
        executable(
            self.stubs / "wget",
            f"#!{sys.executable}\nimport json, sys\nfrom pathlib import Path\n"
            f"sys.dont_write_bytecode = True\n"
            f"sys.path.insert(0, {str(self.repo / 'travel/bond-agent')!r})\n"
            "from zippie import build\n"
            f"print(json.dumps({{'config_path': {config_path!r}, 'build': build.build_info("
            f"Path({str(self.file('/opt/zippie-agent/zippie'))!r}), "
            f"Path({str(self.file('/etc/zippie/build.json'))!r}), {config_sha!r})}}))\n",
        )

    def picture(self) -> dict:
        """Every file on the router, with its bytes and the time it was written."""
        return {
            str(p.relative_to(self.root)): (p.lstat().st_mtime_ns, p.read_bytes())
            for p in sorted(self.root.rglob("*"))
            if p.is_file() and "__pycache__" not in p.parts
        }

    def deploy(self, *flags: str, **env) -> str:
        keep = {
            k: v for k, v in os.environ.items() if k not in ("NEXTDNS_PROFILE", "ZIPPIE_SSH_OPTS")
        }
        done = subprocess.run(
            ["bash", str(self.repo / "scripts/deploy-openwrt.sh"), "router", *flags],
            env={**keep, "PATH": f"{self.local}:{os.environ['PATH']}", **env},
            capture_output=True,
            text=True,
            timeout=120,
        )
        self.code, self.said = done.returncode, done.stdout + done.stderr
        return self.said

    def reason(self) -> str:
        """`why_install` alone, with what the script knows when it calls it."""
        stamp = self.recorded
        body = f"""
        . {REPO / "scripts/lib/ship-bond-qos.sh"}; . {self.repo / LIB}
        {CRON_LIST}
        REMOTE_CONFIG={CONFIG}
        md5_of() {{ md5sum "$1" | cut -d' ' -f1; }}
        ssh_run() {{ ssh root@router "$@"; }}
        REPO_ROOT={self.repo} STAMP=/etc/zippie/build.json STATUS_URL=unused EXTRA=
        HELPER_SCRIPTS=({self.helpers}) REQUIRED_PKGS={" ".join(self.wanted)!r}
        KEYS_MODE=recorded RESOLVER_AS_WANTED=1 ROLLBACKS_FIRED=1 ROLLBACKS_AT_LAST_DEPLOY=1
        COMMIT={stamp["commit"]} LOCAL_FP={stamp["fingerprint"]} ENGINE_SHA={stamp["engine_sha256"]}
        CONFIG_SHA={stamp["config_sha256"]} CONFIG_WAS={stamp["config_sha256"]}
        why_install"""
        done = subprocess.run(
            ["bash", "-euo", "pipefail", "-c", body],
            env={**os.environ, "PATH": f"{self.local}:{os.environ['PATH']}"},
            capture_output=True,
            text=True,
            timeout=60,
        )
        assert done.returncode == 0, done.stderr
        return done.stdout.strip()


@pytest.fixture(scope="module")
def built(tmp_path_factory):
    return Bench(tmp_path_factory.mktemp("bench"))


@pytest.fixture()
def bench(built):
    """The router as a finished deploy leaves it, whatever the last test did."""
    shutil.rmtree(built.root)
    built.install()
    built.log.write_text("")
    return built


def test_a_second_deploy_changes_nothing_and_does_not_restart_the_agent(bench):
    before = bench.picture()
    said = bench.deploy()
    assert bench.code == 0, said
    assert NOTHING_TO_DO in said
    assert INSTALLING not in said
    assert bench.picture() == before
    asked = bench.log.read_text()
    for risky in (
        "/etc/init.d/zippie restart",
        "cat >",
        "crontab /tmp",
        "uci set",
        "reload",
        "rollback.sh snapshot",
        "mv ",
    ):
        assert risky not in asked, risky


def test_reinstall_installs_anyway(bench):
    said = bench.deploy("--reinstall")
    assert INSTALLING in said and NOTHING_TO_DO not in said


def edit(path):
    return lambda b: b.file(path).open("a").write("# by hand\n")


def remove(path):
    return lambda b: b.file(path).unlink()


def cron(old, new):
    return lambda b: b.cron(CRONTAB.replace(old, new, 1))


def swap(one, other):
    def change(b):
        first, second = b.file(one), b.file(other)
        kept = first.read_bytes()
        first.write_bytes(second.read_bytes())
        second.write_bytes(kept)

    return change


def uci(key, value):
    return lambda b: b.uci(**{key: value})


AGENT = "the running agent is not the one that was deployed"
LEFT = {
    "a helper edited": (edit("/etc/zippie/watchdog.sh"), "/etc/zippie/watchdog.sh is not the file"),
    "a helper gone": (remove("/usr/bin/zippie-guest-deny"), "/usr/bin/zippie-guest-deny is not"),
    "keep list gone": (remove("/lib/upgrade/keep.d/zippie"), "/lib/upgrade/keep.d/zippie is not"),
    "not executable": (
        lambda b: b.file("/etc/init.d/zippie").chmod(0o644),
        "/etc/init.d/zippie is",
    ),
    "package edited": (edit("/opt/zippie-agent/zippie/agent.py"), AGENT),
    "engine edited": (edit("/opt/zippie-agent/zippie/bin/zippie-datapath"), AGENT),
    "old config in memory": (lambda b: b.agent_runs("0" * 64), AGENT),
    "agent down": (lambda b: executable(b.stubs / "wget", "#!/bin/sh\nexit 1\n"), "does not say"),
    "no stamp": (remove("/etc/zippie/build.json"), "no finished deploy is recorded"),
    "another commit": (lambda b: b.stamp(commit="0000000"), "was of something else"),
    "no boot link": (remove("/etc/rc.d/S99zippie"), "does not start at boot"),
    "cron line off": (cron("*/2 * * * *", "# */2 * * * *"), "exactly once: */2 * * * * /etc/"),
    "one of two off": (cron("23 * * * *", "# 23 * * * *"), "exactly once: 23 * * * *"),
    "watchdog once a day": (cron(WATCHDOG, WATCHDOG.replace("* * *", "0 3 *", 1)), WATCHDOG),
    "watchdog with an argument": (cron(WATCHDOG, WATCHDOG + " --off"), WATCHDOG),
    "guard never run": (cron("/etc/zippie/lan-guard", "true /etc/zippie/lan-guard"), "lan-guard"),
    "watchdog twice": (cron("", OURS.splitlines(True)[1]), WATCHDOG),
    "watchdog a second way": (cron("", "0 3 * * * /etc/zippie/watchdog.sh\n"), "another line"),
    "two files swapped": (swap("/etc/init.d/zippie", "/usr/bin/zippie"), "/etc/init.d/zippie is"),
    "agent of the snapshot": (
        lambda b: b.agent_runs(b.config_sha, "/etc/zippie/rollback/zippie.toml"),
        AGENT,
    ),
    "rollback armed": (cron("", "5 5 * * * /etc/zippie/deploy-rollback.sh\n"), "still scheduled"),
    "restart armed": (cron("", "5 5 * * * /etc/zippie/restart-once.sh\n"), "still scheduled"),
    "package missing": (lambda b: b.packages(["curl"]), "a package is missing: python3-light"),
    "new BSSID": (uci("wireless.mt798111.random_bssid", "1"), "a radio changes its BSSID"),
    "no shaper": (uci("sqm.pbz0", None), "no shaper section"),
    "old shaper": (uci("sqm.pbz0.script", "piece_of_cake.qos"), "names the old script"),
}


@pytest.mark.parametrize("case", LEFT)
def test_anything_not_as_a_deploy_leaves_it_is_installed(bench, case):
    change, reason = LEFT[case]
    change(bench)
    assert reason in bench.reason()


def test_a_test_build_in_the_web_root_is_installed_over(bench):
    bench.file("/www").mkdir()
    bench.file("/www/app-TESTKEY.apk").write_text("")
    assert "a test build is in the web root" in bench.reason()


def test_the_router_as_deployed_gives_no_reason(bench):
    assert bench.reason() == ""


def test_a_shaper_chosen_by_hand_is_no_reason(bench):
    """A deploy leaves it alone, so an install would restart the bond for nothing."""
    uci("sqm.pbz0.script", "simple.qos")(bench)
    assert bench.reason() == ""


@pytest.mark.parametrize("before", ["", CRONTAB, "17 3 * * * /etc/zippie/watchdog.sh --old\n"])
def test_the_table_that_the_deploy_writes_is_the_one_it_compares_with(tmp_path, before):
    armed = "5 5 * * * /etc/zippie/deploy-rollback.sh\n"
    table = tmp_path / "table"
    table.write_text(THEIRS + armed + before.replace(THEIRS, ""))
    executable(
        tmp_path / "crontab", f'#!/bin/sh\n[ "$1" = -l ] && exec cat {table}\ncat "$1" > {table}\n'
    )
    write = re.search(r'^say "installing cron entries"$.*?^echo "  cron: .*?$', SCRIPT, re.M | re.S)
    new = re.search(r"crontab (\S+); rm", write[0])[1]
    body = f"""
    say() {{ :; }}; die() {{ echo "$*"; exit 1; }}
    ssh_run() {{ sh -c "$1"; }}
    . {REPO / LIB}
    {CRON_LIST}
    """ + write[0].replace(new, str(tmp_path / "ct.new"))
    done = subprocess.run(
        ["bash", "-euo", "pipefail", "-c", body],
        env={**os.environ, "PATH": f"{tmp_path}:{os.environ['PATH']}"},
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert done.returncode == 0, done.stdout + done.stderr
    assert table.read_text() == THEIRS + armed + OURS


def test_a_connection_that_drops_is_never_read_as_nothing_to_install(bench):
    """Each read in turn is the one that fails."""
    assert bench.reason() == ""
    ssh = bench.local / "ssh"
    whole = ssh.read_text()
    try:
        for lost in ("wget", "cat ", "for f in", "crontab", "\n"):
            executable(
                ssh,
                whole.replace(
                    "stdin = ", f"if command.startswith({lost!r}):\n    sys.exit(255)\nstdin = "
                ),
            )
            assert bench.reason() != "", lost
    finally:
        executable(ssh, whole)


@pytest.mark.parametrize(
    "change",
    [
        lambda b: b.file("/etc/zippie/zippie.toml").open("a").write("# by hand\n"),
        lambda b: b.file("/etc/zippie/ssh-key-comments").unlink(),
        lambda b: b.stamp(rollbacks_fired=0),
        uci("nextdns.main.report_client_info", "0"),
    ],
    ids=["config", "no recorded keys", "a rollback fired", "resolver option"],
)
def test_the_script_goes_on_and_says_why(bench, change):
    change(bench)
    said = bench.deploy()
    assert INSTALLING in said, said
    assert "  installing: " in said and NOTHING_TO_DO not in said


def test_a_changed_profile_is_installed(bench):
    assert INSTALLING in bench.deploy(NEXTDNS_PROFILE="def456")


def test_a_supplied_key_set_is_installed(bench, tmp_path):
    keys = tmp_path / "keys"
    keys.write_text("ssh-ed25519 AAAA operator\n")
    assert INSTALLING in bench.deploy("--ssh-keys", str(keys))


def test_every_file_the_deploy_checks_after_a_copy_is_compared():
    """A new install path that is missing from the list would never be repaired."""
    script = (REPO / "scripts/deploy-openwrt.sh").read_text()
    listed = (REPO / LIB).read_text()
    paths = set(re.findall(r"cat > (/[\w./-]+[\w-])", script))
    paths |= set(re.findall(r"[\w.-]+:(/[\w-][\w./-]+):\d{3}", script))
    paths -= {"/etc/dropbear/authorized_keys.new", "/etc/zippie/ssh-key-comments"}
    paths = {p for p in paths if p != "/etc/zippie"}
    assert len(paths) >= 7, paths
    assert not [p for p in paths if p not in listed]
