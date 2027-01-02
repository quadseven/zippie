"""The deploy ships the Go engine with the package, proves it, and can undo it (#733).

The functions of scripts/lib/ship-engine.sh run here for real against a stand-in
root: `ssh_run` becomes a local shell and the package lives in a temporary
directory. The order inside the deploy itself is a text assertion, the shape this
repo uses for the parts that need a router.
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest
from go_engine import go_binary  # noqa: F401

from zippie import build
from zippie.config import load_toml
from zippie.go_datapath import DEFAULT_BINARY
from zippie.models import PolicyConfig

REPO = Path(__file__).resolve().parents[3]
DEPLOY = REPO / "scripts" / "deploy-openwrt.sh"
LIB = REPO / "scripts" / "lib" / "ship-engine.sh"
ROLLBACK = REPO / "travel" / "gl-mt3000" / "deploy-rollback.sh"

PRELUDE = f"""
set -euo pipefail
say() {{ echo "== $*"; }}
die() {{ echo "FAILED: $*" >&2; exit 1; }}
sha256_of() {{ sha256sum "$1" | cut -d' ' -f1; }}
ssh_run() {{ sh -c "$*"; }}
. {LIB}
"""


def sh(body: str, **env) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["bash", "-c", PRELUDE + body],
        env={**os.environ, **{k: str(v) for k, v in env.items()}},
        capture_output=True,
        text=True,
        timeout=300,
    )


@pytest.fixture()
def root(tmp_path):
    """A router with an older package installed and no engine in it."""
    package = tmp_path / "opt" / "zippie"
    package.mkdir(parents=True)
    (package / "agent.py").write_text("OLD = 1\n", encoding="ascii")
    return package.parent


@pytest.fixture()
def engine(tmp_path):
    """A stand-in for a built engine: it answers -version like the real one."""
    path = tmp_path / "built" / "zippie-datapath"
    path.parent.mkdir()
    path.write_text('#!/bin/sh\necho "zippie-datapath abc1234 linux/arm64"\n', encoding="ascii")
    path.chmod(0o755)
    return path


def ship(root, engine, commit="abc1234", body="ship_engine"):
    return sh(
        body,
        REMOTE_ROOT=root,
        REMOTE_PKG=root / "zippie",
        ENGINE_BIN=engine,
        ENGINE_SHA=hashlib.sha256(engine.read_bytes()).hexdigest(),
        COMMIT=commit,
    )


def installed(root):
    return root / "zippie" / "bin" / "zippie-datapath"


def _build_engines(tmp_path_factory):
    """Build the arm64 (twice, for reproducibility) and host-arch engines in parallel."""
    arm64_dir = tmp_path_factory.mktemp("engine_arm64")
    host_dir = tmp_path_factory.mktemp("engine_host")

    def _build_arm64():
        return sh(
            'build_engine arm64 "$OUT/a"; one=$ENGINE_SHA; echo "sha=${one}";'
            ' build_engine arm64 "$OUT/b";'
            ' [ "$one" = "$ENGINE_SHA" ] && echo same',
            OUT=arm64_dir,
            COMMIT="abc1234",
        )

    def _build_host():
        return sh(
            'build_engine "$(go env GOARCH)" "$OUT" && "$OUT/zippie-datapath" -version',
            OUT=host_dir,
            COMMIT="abc1234",
        )

    with ThreadPoolExecutor(max_workers=2) as pool:
        arm64_fut = pool.submit(_build_arm64)
        host_fut = pool.submit(_build_host)
        return {
            "arm64_dir": arm64_dir,
            "arm64": arm64_fut.result(),
            "host": host_fut.result(),
        }


@pytest.fixture(scope="module")
def _built_engines(tmp_path_factory, go_binary):  # noqa: F811
    return _build_engines(tmp_path_factory)


def test_build_engines_uses_distinct_dirs_and_propagates_errors(monkeypatch, tmp_path_factory):
    calls = []

    def fake_sh(body: str, **env):
        calls.append((body, env["OUT"], env["COMMIT"]))
        return subprocess.CompletedProcess(["bash"], 0, stdout="ok\n", stderr="")

    monkeypatch.setattr(sys.modules[__name__], "sh", fake_sh)
    built = _build_engines(tmp_path_factory)
    # Two build invocations: one arm64 pair (a + b) and one host-arch build, in distinct dirs.
    assert len(calls) == 2
    assert len({out for _, out, _ in calls}) == 2
    assert all(commit == "abc1234" for _, _, commit in calls)
    assert built["arm64"].returncode == 0 and built["host"].returncode == 0

    def failing_sh(body: str, **env):
        if "GOARCH" in body:
            raise RuntimeError("host-build-boom")
        return subprocess.CompletedProcess(["bash"], 0, stdout="ok\n", stderr="")

    monkeypatch.setattr(sys.modules[__name__], "sh", failing_sh)
    with pytest.raises(RuntimeError, match="host-build-boom"):
        _build_engines(tmp_path_factory)


def test_the_router_program_is_static_arm64_from_this_commit(_built_engines):
    done = _built_engines["arm64"]
    assert done.returncode == 0, done.stderr
    program = (_built_engines["arm64_dir"] / "a" / "zippie-datapath").read_bytes()
    assert program[:5] == b"\x7fELF\x02"  # 64-bit
    assert int.from_bytes(program[18:20], "little") == 183  # EM_AARCH64
    # A dynamic program names its loader; the router has no glibc one.
    assert b"ld-linux" not in program and b"/lib/ld" not in program
    assert b"abc1234" in program
    assert f"sha={hashlib.sha256(program).hexdigest()}" in done.stdout


def test_two_builds_of_one_commit_are_the_same_bytes(_built_engines):
    done = _built_engines["arm64"]
    assert done.returncode == 0, done.stderr
    assert "same" in done.stdout, done.stderr


def test_the_real_program_names_its_commit(_built_engines):
    """Built for this machine, so that it can run here."""
    done = _built_engines["host"]
    assert done.returncode == 0, done.stderr
    assert "zippie-datapath abc1234 " in done.stdout, done.stderr


def test_it_lands_where_the_agent_looks(root, engine):
    done = ship(root, engine)
    assert done.returncode == 0, done.stderr
    assert installed(root).read_bytes() == engine.read_bytes()
    assert os.access(installed(root), os.X_OK)
    package = Path(build.__file__).resolve().parent
    assert installed(root).relative_to(root / "zippie") == DEFAULT_BINARY.relative_to(package)


def test_a_short_copy_is_refused_and_the_old_engine_stays(root, engine):
    installed(root).parent.mkdir()
    installed(root).write_text("the old engine", encoding="ascii")
    # The pipe to the router delivers only the first ten bytes.
    done = ship(
        root,
        engine,
        body='ssh_run() { case "$*" in "cat >"*) head -c 10 | sh -c "$*";; *) sh -c "$*";; esac; }\n'
        "ship_engine",
    )
    assert done.returncode != 0
    assert "NOT restarted" in done.stderr
    assert installed(root).read_text(encoding="ascii") == "the old engine"
    assert [p.name for p in installed(root).parent.iterdir()] == ["zippie-datapath"]


@pytest.mark.parametrize(
    "script", ["#!/bin/sh\nexit 1\n", '#!/bin/sh\necho "zippie-datapath 9999999 linux/arm64"\n']
)
def test_an_engine_that_does_not_run_or_is_another_commit_is_refused(root, engine, script):
    engine.write_text(script, encoding="ascii")
    done = ship(root, engine)
    assert done.returncode != 0
    assert "NOT restarted" in done.stderr
    assert not installed(root).exists()


def test_a_warning_from_ssh_does_not_refuse_a_good_engine(root, engine):
    done = ship(
        root,
        engine,
        body='ssh_run() { echo "ssh: a warning" >&2; sh -c "$*"; }\nship_engine',
    )
    assert done.returncode == 0, done.stderr
    assert installed(root).exists()


@pytest.mark.parametrize(
    ("machine", "arch"), [("aarch64", "arm64"), ("x86_64", "amd64"), ("mips", "")]
)
def test_the_router_says_which_program_it_needs(machine, arch):
    done = sh(f'ssh_run() {{ echo {machine}; }}; echo "[$(engine_arch)]"')
    assert done.stdout.strip() == f"[{arch}]"


def test_a_full_flash_is_refused_before_anything_changes(root, engine):
    done = ship(
        root,
        engine,
        body='ssh_run() { case "$*" in df*) printf "F K U A\\n/ 9 9 0 9 /\\n";; *) sh -c "$*";; esac; }\n'
        "check_engine_space",
    )
    assert done.returncode != 0
    assert "NOTHING has been changed" in done.stderr
    assert ship(root, engine, body="check_engine_space").returncode == 0


@pytest.mark.parametrize("had_engine", [True, False])
def test_the_rollback_puts_the_old_engine_back(root, engine, tmp_path, had_engine):
    """The real rollback script, with its fixed paths moved under the root."""
    if had_engine:
        installed(root).parent.mkdir()
        installed(root).write_text("the old engine", encoding="ascii")
    subprocess.run(
        ["cp", "-a", str(root / "zippie"), str(root / "zippie.deploy-rollback")], check=True
    )
    (root / "zippie" / "agent.py").write_text("NEW = 1\n", encoding="ascii")
    assert ship(root, engine).returncode == 0

    stubs = tmp_path / "stubs"
    stubs.mkdir()
    for name in ("crontab", "logger", "ip", "sleep"):
        (stubs / name).write_text("#!/bin/sh\nexit 0\n", encoding="ascii")
        (stubs / name).chmod(0o755)
    script = tmp_path / "rollback.sh"
    text = (
        ROLLBACK.read_text(encoding="utf-8")
        .replace("/opt/zippie-agent", str(root))
        .replace("/etc/", f"{tmp_path}/etc/")
    )
    text, moved = re.subn(r"(?m)^LOG_FILE=.*$", f"LOG_FILE={tmp_path}/rollback.log", text)
    assert moved == 1
    script.write_text(text, encoding="utf-8")
    subprocess.run(["sh", str(script)], env={**os.environ, "PATH": f"{stubs}:{os.environ['PATH']}"})

    assert (root / "zippie" / "agent.py").read_text(encoding="ascii") == "OLD = 1\n"
    if had_engine:
        assert installed(root).read_text(encoding="ascii") == "the old engine"
    else:
        assert not installed(root).exists()


def test_the_deploy_runs_the_steps_in_a_safe_order():
    code = "\n".join(
        line
        for line in DEPLOY.read_text(encoding="utf-8").splitlines()
        if not line.lstrip().startswith("#")
    )
    order = [
        'say "dry run - nothing was changed"',
        'build_engine "${ENGINE_ARCH}"',
        "check_engine_space\n",
        'say "arming the rollback"',
        'say "verifying transfer"',
        "ship_engine\n",
        'say "restarting agent',
        '"engine_sha256":"%s"',
    ]
    at = [code.index(step) for step in order]
    assert at == sorted(at)
    # An uncommitted engine must not ship under a clean commit either.
    assert 'diff --quiet HEAD -- "${PKG_SRC}" "${ENGINE_SRC}" "${CONFIG_SRC}"' in code


def test_the_travel_router_runs_go_and_the_default_stays_python():
    """Every deploy writes the router's settings from this file, so a line set by
    hand on the router lasts only until the next one."""
    router = load_toml(REPO / "travel" / "gl-mt3000" / "zippie.toml")
    assert router["policy"]["datapath"] == "packet"  # the engine setting needs it
    assert router["policy"]["datapath_impl"] == "go"
    assert PolicyConfig().datapath_impl == "python"


# ---- the deploy record ---------------------------------------------------


@pytest.fixture()
def stamped(root, engine, tmp_path):
    ship(root, engine)
    package = root / "zippie"
    stamp = tmp_path / "build.json"

    def info(**fields):
        stamp.write_text(
            json.dumps({"fingerprint": build.fingerprint(package), **fields}), encoding="ascii"
        )
        return build.build_info(package, stamp)

    return info


def test_an_engine_that_matches_the_stamp_is_reported(stamped, engine):
    digest = hashlib.sha256(engine.read_bytes()).hexdigest()
    info = stamped(engine_sha256=digest)
    assert info["engine_sha256"] == digest
    assert info["engine_matches_deploy"] is True
    assert info["matches_deploy"] is True


@pytest.mark.parametrize("damage", ["replaced", "removed"])
def test_a_changed_engine_is_drift(stamped, engine, root, damage):
    digest = hashlib.sha256(engine.read_bytes()).hexdigest()
    if damage == "replaced":
        installed(root).write_text("by hand", encoding="ascii")
    else:
        installed(root).unlink()
    info = stamped(engine_sha256=digest)
    assert info["engine_matches_deploy"] is False
    assert info["code_matches_deploy"] is True
    assert info["matches_deploy"] is False


@pytest.mark.parametrize("fields", [{}, {"engine_sha256": ""}])
def test_a_stamp_that_names_no_engine_is_unknown_and_not_drift(stamped, fields):
    info = stamped(**fields)
    assert info["engine_matches_deploy"] is None
    assert info["matches_deploy"] is True


def test_the_engine_does_not_change_the_module_fingerprint(root, engine):
    """drift-check.sh and check-device-drift.py compute the fingerprint from a
    source tree, which holds no engine. It must still equal the router's."""
    before = build.fingerprint(root / "zippie")
    ship(root, engine)
    assert build.fingerprint(root / "zippie") == before
