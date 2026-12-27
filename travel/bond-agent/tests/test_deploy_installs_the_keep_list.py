"""A firmware upgrade must not take the agent with it.

On 2026-12-19 the travel router took a vendor firmware upgrade with its
settings kept, and the whole agent was gone afterwards: package, config, keys,
the pinned runtime, the boot service. An upgrade that keeps settings keeps only
the paths named in /etc/sysupgrade.conf and /lib/upgrade/keep.d/*, and nothing
named the agent. The crontab survived, so cron kept calling scripts that no
longer existed.

`test_every_path_the_scripts_write_is_kept` reads the paths out of the deploy and
the runtime installer, so a new one fails here until the list names it. It sees a
redirect, `cp`, `mv`, `ln`, `install`, `tee`, `touch`, `sed -i` and `tar -C` to an
absolute path. It does not see what a command writes without naming the file: `uci`
and `crontab`, whose files the firmware keeps itself, and `enable`, whose rc.d links
have a test of their own below.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]
DEPLOY = REPO_ROOT / "scripts" / "deploy-openwrt.sh"
RUNTIME = REPO_ROOT / "scripts" / "install-runtime.sh"
KEEP = REPO_ROOT / "travel" / "gl-mt3000" / "zippie.keep"
INIT = REPO_ROOT / "travel" / "gl-mt3000" / "zippie.init"


@pytest.fixture(scope="module")
def kept() -> list[str]:
    lines = [line.strip() for line in KEEP.read_text().splitlines()]
    return [line for line in lines if line and not line.startswith("#")]


@pytest.fixture(scope="module")
def deploy() -> str:
    return DEPLOY.read_text()


def _is_kept(path: str, kept: list[str]) -> bool:
    return any(k in (path, path + "/") or (k.endswith("/") and path.startswith(k)) for k in kept)


# In memory, or gone before the installer ends.
IN_MEMORY = {"tmp", "dev"}
NOT_KEPT = ("/opt/python.new", "/opt/python.old", "/opt/zippie-runtime.stage")


def written_paths(script: str) -> set[str]:
    """Every absolute path a shell script writes a file to, or unpacks into."""
    text = script.replace("\\\n", " ")
    text = "\n".join(x for x in text.splitlines() if not x.lstrip().startswith("#"))
    fixed = dict(re.findall(r'^([A-Z_]+)="?([^"\s]+)"?$', text, re.MULTILINE))
    for _ in fixed:  # one may name another
        text = re.sub(r"\$\{(\w+)\}", lambda m: fixed.get(m[1], m[0]), text)
    text = re.sub(r"[\"']", " ", text)
    found = set(re.findall(r"(?<!-)>\s*(/\S+)", text))
    for command in re.split(r"[;\n|&(){}]+(?!\w+\})", text):
        words = command.split()
        while words and words[0] in ("if", "then", "do", "else", "!", "ssh_run"):
            words = words[1:]
        if not words:
            continue
        if words[0] == "tar" and "-C" in words:
            found.add(words[words.index("-C") + 1] + "/")
        elif words[0] in ("cp", "mv", "ln", "install", "tee", "touch") or words[:2] == [
            "sed",
            "-i",
        ]:
            found.add([w for w in words if not w.startswith((">", "<", "2>"))][-1])
    return {
        p.rstrip(";")
        for p in found
        if p.startswith("/") and p.split("/")[1] not in IN_MEMORY and not p.startswith(NOT_KEPT)
    }


@pytest.mark.parametrize(
    ("line", "path"),
    [
        ('ssh_run "cat > /usr/bin/new && chmod +x /usr/bin/new" < "${SRC}"', "/usr/bin/new"),
        ("ssh_run 'set -e\nln -sf /opt/python/bin/pip /usr/bin/pip\ntrue'", "/usr/bin/pip"),
        ('ssh_run "[ -f /etc/a ] && cp /etc/a /etc/b || true"', "/etc/b"),
        ('ssh_run "mv ${A}.new ${A} && chmod 0644 ${A}"', "/srv/a"),
        ('tar czf - x | ssh_run "tar xzf - -C /srv/pkg"', "/srv/pkg/"),
        ('ssh_run "sed -i s/a/b/ /etc/rc.local"', "/etc/rc.local"),
        ('ssh_run "echo x \\\n  >> /etc/profile"', "/etc/profile"),
    ],
)
def test_a_new_path_is_found_and_is_not_kept(kept, line, path):
    assert written_paths("A=/srv/a\n" + line) == {path}
    assert not _is_kept(path, kept)


@pytest.mark.parametrize(
    "line",
    [
        "# cat > /etc/only-a-comment",
        'cp "${SRC}" "${WORK}/x"',
        'echo "python3 -> /opt/python: ${got}"',
        'ssh_run "cat /etc/zippie/env 2>/dev/null"',
        'ssh_run "crontab -l > /tmp/ct; rm -f /etc/gone"',
    ],
)
def test_what_does_not_stay_on_the_router_is_not_found(line):
    assert written_paths(line) == set()


@pytest.mark.parametrize(
    ("script", "some"),
    [
        (
            DEPLOY,
            {
                "/etc/init.d/zippie",
                "/usr/bin/zippie",
                "/lib/upgrade/keep.d/zippie",
                "/etc/zippie/zippie.toml",
                "/opt/zippie-agent/zippie/",
            },
        ),
        (RUNTIME, {"/opt/python", "/usr/bin/python3", "/usr/bin/python"}),
    ],
    ids=["deploy", "runtime installer"],
)
def test_every_path_the_scripts_write_is_kept(kept, script, some):
    found = written_paths(script.read_text())
    assert some <= found, "the reader no longer sees paths that are written"
    assert _lost(found, kept) == set()


def test_a_file_staged_beside_a_kept_one_is_not_lost(kept):
    """`x.new` is written, checked and moved over `x`. Beside a path nobody keeps it counts."""
    assert _lost({"/usr/bin/zippie.new", "/etc/other.new"}, kept) == {"/etc/other.new"}


def _lost(found: set[str], kept: list[str]) -> set[str]:
    return {p for p in found if not _is_kept(p.removesuffix(".new"), kept)}


def test_every_entry_is_an_absolute_path(kept):
    assert kept, "the keep list is empty"
    for entry in kept:
        assert entry.startswith("/"), entry
        assert " " not in entry, entry


def test_the_deploy_installs_the_keep_list(deploy):
    assert "travel/gl-mt3000/zippie.keep" in deploy
    assert "/lib/upgrade/keep.d/zippie" in deploy


def test_the_keep_list_keeps_itself(kept):
    """Or the upgrade after next has nothing to read."""
    assert _is_kept("/lib/upgrade/keep.d/zippie", kept)


def test_the_agent_package_and_its_config_are_kept(kept, deploy):
    root = re.search(r"^REMOTE_ROOT=(\S+)$", deploy, re.MULTILINE)
    assert root, "the deploy no longer assigns REMOTE_ROOT"
    assert _is_kept(root.group(1).strip('"') + "/zippie/__init__.py", kept)
    for path in ("/etc/zippie/zippie.toml", "/etc/zippie/keys.json", "/etc/zippie/env"):
        assert _is_kept(path, kept), path


def test_the_boot_service_is_kept(kept, deploy):
    # /usr/bin/zippie is what the deploy writes travel/gl-mt3000/zippie.wrapper to.
    for path in ("/etc/init.d/zippie", "/usr/bin/zippie"):
        assert path in deploy, f"the deploy no longer installs {path}"
        assert _is_kept(path, kept), path
    init = INIT.read_text()
    start = re.search(r"^START=(\d+)$", init, re.MULTILINE)
    stop = re.search(r"^STOP=(\d+)$", init, re.MULTILINE)
    assert start and stop, "zippie.init has no START/STOP"
    assert _is_kept(f"/etc/rc.d/S{start.group(1)}zippie", kept)
    assert _is_kept(f"/etc/rc.d/K{stop.group(1)}zippie", kept)


def test_the_pinned_runtime_is_kept(kept):
    runtime = RUNTIME.read_text()
    assert "/opt/python" in runtime
    assert _is_kept("/opt/python/bin/python3", kept)
    assert _is_kept("/usr/bin/python3", kept)
