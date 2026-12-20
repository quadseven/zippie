"""Enrolled router recovery. The boot copy runs independently of the installed package."""

from __future__ import annotations

import base64
import hashlib
import io
import ipaddress
import re
import json
import os
import tempfile
import zipfile
import subprocess
import time
import http.client
import sys
from pathlib import Path

import musterwrt as muster

try:
    import tomllib
except ImportError:
    import tomli as tomllib


def matches(path, data, mode):
    return (
        path.is_file()
        and not path.is_symlink()
        and path.stat().st_mode & 0o777 == mode
        and path.read_bytes() == data
    )


def put(path, data, mode):
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as pending:
        tmp = Path(pending.name)
        try:
            pending.write(data)
            pending.flush()
            os.fchmod(pending.fileno(), mode)
            os.fsync(pending.fileno())
            os.replace(tmp, path)
        finally:
            tmp.unlink(missing_ok=True)


def _release(boot, desired):
    raw = base64.b64decode(desired["archive"], validate=True)
    pin = (boot / "release.sha256").read_text().strip()
    if (
        desired["service"] != "enabled"
        or desired["release"] != pin
        or hashlib.sha256(raw).hexdigest() != pin
    ):
        raise muster.Refused("undeclared release")
    return raw, pin


def _configuration(desired):
    config = base64.b64decode(desired["config"], validate=True)
    parsed = tomllib.loads(config.decode())
    # The firmware default under /var disappears on reboot. The installer
    # protects the enrollment records at the configured persistent path.
    if parsed.get("agent", {}).get("state_dir") != "/etc/zippie/state":
        raise muster.Refused("the agent must use the retained enrollment directory")
    if (
        not parsed["home"]["endpoint"]
        or not parsed["home"]["server_public_key"]
        or not parsed["paths"]
    ):
        raise muster.Refused("incomplete configuration")
    if re.search(
        r"\.(?:invalid|example|test|localhost)(?![a-z0-9-])|\bexample\.(?:com|org|net)\b|\b(?:192\.0\.2|198\.51\.100|203\.0\.113)\.|2001:0?db8|<[^>]+>",
        json.dumps(parsed),
        re.I,
    ):
        raise muster.Refused("unrendered configuration")
    return config, parsed


def _packet_paths(desired, parsed):
    paths = json.loads(base64.b64decode(desired["paths"], validate=True))
    if (
        not isinstance(paths, dict)
        or not paths
        or not set(paths) <= {item["name"] for item in parsed["paths"]}
    ):
        raise muster.Refused("no matching packet identity")
    for value in paths.values():
        if (
            not isinstance(value, dict)
            or not isinstance(value.get("address_cidr"), str)
            or len(base64.b64decode(value["private_key"], validate=True)) != 32
        ):
            raise muster.Refused("invalid packet identity")
        ipaddress.ip_interface(value["address_cidr"])
    return paths


def _validate_build(boot, raw, parsed):
    archive_path = boot / "release.zip"
    if not matches(archive_path, raw, 0o600):
        put(archive_path, raw, 0o600)
    # Parse with the requested build, even when no agent is installed.
    check = subprocess.run(
        [
            sys.executable,
            "-I",
            "-c",
            "import sys,json; sys.path.insert(0,sys.argv[1]); "
            "from zippie.config import parse_config; parse_config(json.load(sys.stdin))",
            str(boot / "release.zip") + "/opt/zippie-agent",
        ],
        input=json.dumps(parsed).encode(),
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        timeout=30,
    )
    if check.returncode or parsed.get("policy", {}).get("datapath") != "packet":
        raise muster.Refused("invalid packet configuration")


def _release_plan(root, raw):
    with zipfile.ZipFile(io.BytesIO(raw)) as archive:
        expected = archive.comment.decode("ascii")
        if len(expected) != 16 or any(
            Path(n).is_absolute() or ".." in Path(n).parts for n in archive.namelist()
        ):
            raise muster.Refused("invalid archive")
        plan = {
            root / name: (archive.read(name), 0o644 if name.endswith(".py") else 0o755)
            for name in archive.namelist()
        }
    return plan, expected


def converge(root, service, healthy):
    """Validate device policy, repair the installation and report its health."""
    boot = root / "etc/zippie-boot"
    state = root / "etc/zippie"
    if (state / "safe-mode").exists():
        raise muster.Refused("safe mode")
    identity = state / "muster"
    key = identity / "device.key"
    certificate = (identity / "device.crt").read_text()
    base = (boot / "base").read_text().strip().rstrip("/")
    if not re.fullmatch(r"https://[a-zA-Z0-9.-]+(?::[0-9]+)?", base):
        raise muster.Refused("invalid policy origin")
    files, revision = muster.fetch_configuration(base, key, certificate)
    desired = muster.parse_app_config(files["app-config"])["zippie.boot"]
    if set(desired) != {"release", "service", "config", "paths", "archive"}:
        raise muster.Refused("invalid boot policy")
    keys = muster.datapath_keys(files)
    raw, pin = _release(boot, desired)
    config, parsed = _configuration(desired)
    paths = _packet_paths(desired, parsed)
    _validate_build(boot, raw, parsed)
    plan, expected = _release_plan(root, raw)
    bond = state / "bond.key"
    record = state / "keys.json"
    merged = muster.merge_into_keys(
        muster.read_keys(record), keys, revision, "/etc/zippie/bond.key"
    )
    merged.pop("private_key", None)
    merged.pop("public_key", None)
    merged["paths"] = paths
    if not (state / "env").exists():
        plan[state / "env"] = ((f"export MUSTER_BASE_URL={base}\n").encode(), 0o600)
    plan[state / "zippie.toml"] = (config, 0o600)
    plan[bond] = (keys[muster.CURRENT].encode(), 0o600)
    if muster.PREVIOUS in keys:
        plan[state / "bond.key.previous"] = (keys[muster.PREVIOUS].encode(), 0o600)
    plan[record] = (json.dumps(merged, sort_keys=True).encode(), 0o600)
    install(plan, boot, service, healthy, expected)
    ready = healthy(expected)
    if ready:
        (boot / "restart.pending").unlink(missing_ok=True)
    report(base, certificate, key, ready, pin)


def _rollback(previous, service, healthy, pending):
    for path, old in previous.items():
        if old.exists():
            os.replace(old, path)
        else:
            path.unlink(missing_ok=True)
    service("restart")
    if healthy(None):
        pending.unlink(missing_ok=True)


def install(plan, boot, service, healthy, expected):
    """Stage changed files and roll back a running installation on startup failure."""
    pending = boot / "restart.pending"
    changed = [
        (p, data, mode)
        for p, (data, mode) in plan.items()
        if not matches(p, data, mode)
    ]
    running = (
        bool(changed) and (boot.parent / "init.d/zippie").is_file() and healthy(None)
    )
    previous = {}
    with tempfile.TemporaryDirectory(dir=boot) as saved:
        if running:
            for path, _, _ in changed:
                old = Path(saved) / str(len(previous))
                if path.is_file():
                    os.link(path, old)
                previous[path] = old
        try:
            for path, content, mode in changed:
                pending.touch(exist_ok=True)
                put(path, content, mode)
            if not service("enabled"):
                service("enable")
            if pending.exists() or not healthy(expected):
                service("restart")
            if running and not healthy(expected):
                raise muster.Unreachable("change failed")
        except (OSError, subprocess.SubprocessError, muster.Unreachable):
            if running:
                _rollback(previous, service, healthy, pending)
            raise


def report(base, certificate, key, ready, pin):
    nonce = muster._post(base + "/v1/auth/challenge", {})["nonce"]
    answer = muster._post(
        base + "/v1/device/report",
        {
            "nonce": nonce,
            "signature_b64": muster.sign_nonce(nonce, key),
            "certificate_pem": certificate,
            "steps": [
                {
                    "name": "boot",
                    "outcome": "ready" if ready else "unhealthy",
                    "concerns": [],
                }
            ],
            "packages": [],
            "build_id": pin,
        },
    )
    if answer.get("accepted") is not True:
        raise muster.Unreachable("report rejected")
    if not ready:
        raise muster.Unreachable("agent not ready")


def status(expected=None):
    client = http.client.HTTPConnection("127.0.0.1", 8787, timeout=4)
    try:
        client.request("GET", "/api/status")
        response = client.getresponse()
        if response.status != 200:
            return False
        body = json.loads(response.read(2**20))
        fingerprint = body.get("build", {}).get("fingerprint")
        return bool(fingerprint) and (expected is None or fingerprint == expected)
    except (OSError, ValueError, http.client.HTTPException):
        return False
    finally:
        client.close()


def agent_pids():
    result = set()
    for cmd in Path("/proc").glob("[0-9]*/cmdline"):
        try:
            parts = cmd.read_bytes().split(b"\0")
        except (FileNotFoundError, ProcessLookupError, PermissionError):
            continue
        if parts[1:4] == [b"-m", b"zippie", b"up"]:
            result.add(int(cmd.parent.name))
    return result


def init(action):
    before = agent_pids() if action == "restart" else set()
    check = action != "enabled"
    result = subprocess.run(
        ["/etc/init.d/zippie", action],
        check=check,
        timeout=60,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    if action == "restart":
        for _ in range(15):
            time.sleep(2)
            current = agent_pids()
            if current and current.isdisjoint(before) and status():
                break
        else:
            raise muster.Unreachable("no new agent")
    return result.returncode == 0


if __name__ == "__main__":
    # The unit is independent of the agent. A temporary outage never stops it.
    while True:
        try:
            converge(Path("/"), init, status)
            sys.exit(0)
        except (
            OSError,
            ValueError,
            TypeError,
            KeyError,
            AttributeError,
            subprocess.SubprocessError,
            muster.Refused,
            muster.Unreachable,
            zipfile.BadZipFile,
        ):
            print("recovery incomplete, retrying", file=sys.stderr)
            time.sleep(90)
