"""Identify the code that is ACTUALLY running, as opposed to what it claims.

`__version__` is a hand-edited constant. On 2026-08-06 the router reported
`"version": "0.1.0"` in `/api/status` while running a `telemetry.py` three days
stale, missing five metrics that shipped monitors already referenced. One of
those monitors had been in Alert for days because its query multiplied a series
that the deployed build does not emit. Nothing in the status stream, the console
or Datadog could have revealed that, because every one of them read the same
hardcoded string.

A version a human edits reports INTENT. This module reports FACT: a digest over
the bytes of every module in the package as it exists on disk. It therefore also
catches edits made directly on the box, which is not hypothetical - the deployed
`telemetry.py` was owned by uid 501 (a macOS user, not root) and sat beside five
`.bak-*` trees.

Two questions, deliberately separated:

* `fingerprint` - what is on disk right now.
* `matches_deploy` - whether that still equals what the deploy tool put there.
  False means someone changed the running copy by hand since.

`/etc/zippie/build.json` is written by `scripts/deploy-openwrt.sh` and is the
only part a deploy can lie about; the fingerprint is computed from the files,
so a stale or forged stamp shows up as a mismatch rather than as agreement.

The digest is cached, keyed on the sorted `(name, st_mtime_ns, st_size)` of
every module in the package. Each call stats the files and rehashes them only
when that signature changes, so adding, removing, rewriting or resizing a module
is seen on the next call. An edit that keeps both the size and the mtime, such as
one followed by `touch -r` or a copy made with `cp -p`, leaves the signature
unchanged and is not seen until the process restarts and the cache starts empty.
"""

from __future__ import annotations

import hashlib
import json
import os
import sys
import threading
from pathlib import Path
from typing import Any

if sys.version_info >= (3, 11):
    import tomllib
else:
    import tomli as tomllib  # type: ignore

# Where the deploy tool records what it believes it installed.
DEPLOY_STAMP = Path("/etc/zippie/build.json")

# Short enough to eyeball in a status page or a log line, long enough that two
# builds colliding is not a thing that happens. Full digest stays available via
# `fingerprint(full=True)` for anything that wants to compare exactly.
SHORT_LEN = 16

_MAX_CACHE_ENTRIES = 16
_CACHE_LOCK = threading.Lock()
_FINGERPRINT_CACHE: dict[Path, tuple[tuple[tuple[str, int, int], ...], str]] = {}
_STAMP_CACHE: dict[Path, tuple[tuple[int, int], dict[str, Any]]] = {}


def _package_dir() -> Path:
    """The directory this module lives in, i.e. the package as installed.

    Resolved from `__file__` rather than an import path so it reports the tree
    that was actually loaded. Two copies of zippie on one box (an editable
    checkout and /opt/zippie-agent) is the normal state on a dev machine, and
    reporting the wrong one is the whole failure this module exists to prevent.
    """
    return Path(__file__).resolve().parent


def _package_stat_key(root: Path) -> tuple[tuple[str, int, int], ...]:
    """Sorted `(name, st_mtime_ns, st_size)` signature for every `*.py` in `root`."""
    entries: list[tuple[str, int, int]] = []
    try:
        with os.scandir(root) as it:
            for entry in it:
                if entry.name.endswith(".py"):
                    st = entry.stat()
                    entries.append((entry.name, st.st_mtime_ns, st.st_size))
    except FileNotFoundError:
        return ()
    entries.sort(key=lambda item: item[0])
    return tuple(entries)


def _package_digest_and_count(root: Path) -> tuple[str, int]:
    """Full SHA-256 hex digest and module count for `root`, stat-cached."""
    stat_key = _package_stat_key(root)
    with _CACHE_LOCK:
        cached = _FINGERPRINT_CACHE.get(root)
        if cached is not None and cached[0] == stat_key:
            return cached[1], len(stat_key)

    digest = hashlib.sha256()
    for name, _, _ in stat_key:
        data = (root / name).read_bytes()
        digest.update(name.encode("utf-8"))
        digest.update(b"\0")
        digest.update(str(len(data)).encode("ascii"))
        digest.update(b"\0")
        digest.update(data)
    hexdigest = digest.hexdigest()

    with _CACHE_LOCK:
        if len(_FINGERPRINT_CACHE) >= _MAX_CACHE_ENTRIES:
            _FINGERPRINT_CACHE.clear()
        _FINGERPRINT_CACHE[root] = (stat_key, hexdigest)
    return hexdigest, len(stat_key)


def fingerprint(package_dir: Path | None = None, full: bool = False) -> str:
    """SHA-256 over every `.py` in the package, in sorted filename order.

    The filename and the byte length are folded in alongside the contents, so
    renaming a module or truncating one changes the digest. Truncation matters
    specifically: the router has no SFTP, files arrive by piping tar over ssh,
    and a short write there is silent.
    """
    root = package_dir or _package_dir()
    hexdigest, _ = _package_digest_and_count(root)
    return hexdigest if full else hexdigest[:SHORT_LEN]


def engine_digest(package_dir: Path | None = None) -> str | None:
    """SHA-256 of the Go engine shipped in the package, or None if there is none.

    NOT PART OF `fingerprint()`. drift-check.sh and check-device-drift.py compute
    that from a source tree, which holds no built program, so folding the engine
    in would report drift on every router for ever. `matches_deploy` covers it
    instead, against the digest in the deploy stamp.
    """
    path = (package_dir or _package_dir()) / "bin" / "zippie-datapath"
    try:
        st = path.stat()
        key = ((path.name, st.st_mtime_ns, st.st_size),)
        with _CACHE_LOCK:
            cached = _FINGERPRINT_CACHE.get(path)
        if cached is not None and cached[0] == key:
            return cached[1]
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
    except FileNotFoundError:
        return None
    with _CACHE_LOCK:
        _FINGERPRINT_CACHE[path] = (key, digest)
    return digest


def module_count(package_dir: Path | None = None) -> int:
    """How many modules went into the fingerprint."""
    root = package_dir or _package_dir()
    return len(_package_stat_key(root))


# [home] keys that are structurally unable to match between a real router and
# the checked-in zippie.toml, and must never be compared byte-for-byte.
#
# `endpoint` and `server_public_key` are PERMANENT placeholders in the
# checked-in file once the repo went public (`travel/gl-mt3000/zippie.toml`'s
# own top-of-[home] comment: "the real value is deliberately not checked in
# ... before running the cat | ssh deploy step, replace <server-public-key>
# with the real value"). `lan_endpoints` is the same shape one level down: a
# per-router home-LAN fact, illustrated in the checked-in file with an
# RFC 5737 example address no real router is ever configured with.
#
# A byte-for-byte config comparison against these three keys therefore
# reports drift on every router, forever - discovered live 2026-09-13/14,
# Datadog monitor 314870899 in permanent Alert on the travel router even though the
# running config was correct. That is exactly the false-positive this
# module's own header warns the CODE fingerprint against ("a commit
# comparison alarms on every docs-only merge"); the config comparison needs
# the same discipline.
CONFIG_HOME_ENVIRONMENT_KEYS = ("endpoint", "server_public_key", "lan_endpoints")


def normalized_config_fingerprint(config_path: Path) -> str:
    """SHA-256 over the config, with per-router/scrubbed [home] fields excluded.

    Parses as TOML rather than comparing bytes so this is immune to the
    excluded keys moving, gaining a trailing comment, or reordering with the
    rest of `[home]` - none of which is drift, all of which would still
    change a raw file hash. `json.dumps(..., sort_keys=True)` over the parsed
    structure is the canonical form compared, the same reasoning
    `fingerprint()` above gives for folding filename and length into the code
    digest rather than trusting raw bytes alone.

    Raises on a missing or unparseable file, deliberately: `fingerprint()`
    above and every call site of this function already treat "could not read
    it" as a distinct, non-drift outcome (`could not hash one side` /
    `cannot fingerprint`), and swallowing the error here would collapse that
    distinction back into a silent empty digest.
    """
    data = tomllib.loads(config_path.read_text())
    home = data.get("home")
    if isinstance(home, dict):
        for key in CONFIG_HOME_ENVIRONMENT_KEYS:
            home.pop(key, None)
    canonical = json.dumps(data, sort_keys=True, default=str).encode("utf-8")
    return hashlib.sha256(canonical).hexdigest()


def _read_stamp(stamp_path: Path) -> dict[str, Any]:
    """The deploy record, or an empty dict if there is not one.

    A missing stamp is the ordinary case for a checkout that was never
    deployed, so it is not an error. A CORRUPT stamp is also not fatal: the
    fingerprint is still true and still worth reporting, and refusing to answer
    would take the status endpoint down over a cosmetic file.
    """
    try:
        st = stamp_path.stat()
    except OSError:
        with _CACHE_LOCK:
            _STAMP_CACHE.pop(stamp_path, None)
        return {}
    key = (st.st_mtime_ns, st.st_size)
    with _CACHE_LOCK:
        cached = _STAMP_CACHE.get(stamp_path)
        if cached is not None and cached[0] == key:
            return dict(cached[1])
    try:
        loaded = json.loads(stamp_path.read_text())
    except (OSError, ValueError):
        result: dict[str, Any] = {}
    else:
        result = loaded if isinstance(loaded, dict) else {}
    with _CACHE_LOCK:
        if len(_STAMP_CACHE) >= _MAX_CACHE_ENTRIES:
            _STAMP_CACHE.clear()
        _STAMP_CACHE[stamp_path] = (key, result)
    return dict(result)


def build_info(
    package_dir: Path | None = None,
    stamp_path: Path | None = None,
    config_sha256: str | None = None,
) -> dict[str, Any]:
    """What is running, and whether it is what was deployed.

    `matches_deploy` is None when there is no stamp to compare against - that is
    "unknown", and it must not be conflated with False, which means the running
    copy has been edited since it was deployed.

    **`matches_deploy` covers the config as well as the code**, and that is the
    whole point of #228. Until then it answered only "are these the modules the
    deploy tool installed", which let the router report `matches_deploy: true`
    on 2026-08-18 while running a six-day-stale `zippie.toml` - the deploy
    script had never shipped the config at all, so the split from #161 existed
    in git and nowhere else. A stamp that can be true while the running bond is
    shaped by a different file is not a deploy record, it is a decoration.

    `config_sha256` is passed in rather than read here, because the agent
    already computed it over the file it actually loaded. Recomputing it from a
    path this module guessed would reintroduce exactly the gap being closed.

    Old stamps carry no `config_sha256`. That is UNKNOWN, not drift, so it
    leaves `config_matches_deploy` as None and `matches_deploy` falls back to
    the code comparison alone - the same "absent is not 0" discipline the
    fingerprint has always had. `engine_sha256` follows the same rule: a stamp
    that names no engine says nothing about one.
    """
    stamp = _read_stamp(stamp_path or DEPLOY_STAMP)
    root = package_dir or _package_dir()
    full_digest, count = _package_digest_and_count(root)
    current = full_digest[:SHORT_LEN]
    deployed = stamp.get("fingerprint")
    code_matches = None if not deployed else deployed == current

    deployed_config = stamp.get("config_sha256")
    if not deployed_config or not config_sha256:
        config_matches = None
    else:
        config_matches = deployed_config == config_sha256

    engine = engine_digest(root)
    deployed_engine = stamp.get("engine_sha256")
    engine_matches = deployed_engine == engine if deployed_engine else None

    if code_matches is None:
        matches_deploy = None
    else:
        known = (code_matches, config_matches, engine_matches)
        matches_deploy = all(match for match in known if match is not None)

    return {
        "fingerprint": current,
        "modules": count,
        "commit": stamp.get("commit"),
        "deployed_at": stamp.get("deployed_at"),
        "matches_deploy": matches_deploy,
        "code_matches_deploy": code_matches,
        "config_matches_deploy": config_matches,
        "engine_sha256": engine,
        "engine_matches_deploy": engine_matches,
    }
