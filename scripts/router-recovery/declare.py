"""Render only on the policy host, against an existing device-scoped policy."""

import argparse
import hashlib
import base64
import os
from pathlib import Path
import re
import tempfile


def declare(pin, config, policy, paths, archive):
    raw = archive.read_bytes()
    if (
        not re.fullmatch("[0-9a-f]{64}", pin)
        or not re.fullmatch(r"[0-9a-f]{64}\.app-config", policy.name)
        or policy.is_symlink()
        or hashlib.sha256(raw).hexdigest() != pin
    ):
        raise ValueError("invalid device policy or release")
    original = policy.read_bytes()
    lines = [
        line
        for line in original.decode().splitlines()
        if not re.match(r"^\s*set(?:-bool)?\s+zippie\.boot\s+", line)
    ]
    lines.extend(
        (
            "set zippie.boot release " + pin,
            "set zippie.boot service enabled",
            "set zippie.boot config " + base64.b64encode(config.read_bytes()).decode(),
            "set zippie.boot paths " + base64.b64encode(paths.read_bytes()).decode(),
            "set zippie.boot archive " + base64.b64encode(raw).decode(),
        )
    )
    rendered = ("\n".join(lines) + "\n").encode()
    if len(rendered) > 1024**2:
        raise ValueError("policy exceeds server limit")
    if original == rendered and policy.stat().st_mode & 0o777 == 0o600:
        return
    with tempfile.NamedTemporaryFile(dir=policy.parent, delete=False) as staging:
        tmp = Path(staging.name)
        try:
            staging.write(rendered)
            staging.flush()
            os.fsync(staging.fileno())
            if policy.read_bytes() != original:
                raise ValueError("policy changed during preparation")
            os.replace(tmp, policy)
        finally:
            tmp.unlink(missing_ok=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("release")
    parser.add_argument("config", type=Path)
    parser.add_argument("policy", type=Path)
    parser.add_argument("paths", type=Path)
    parser.add_argument("archive", type=Path)
    args = parser.parse_args()
    try:
        declare(args.release, args.config, args.policy, args.paths, args.archive)
    except (ValueError, OSError):
        parser.exit(1, "could not prepare device policy\n")
