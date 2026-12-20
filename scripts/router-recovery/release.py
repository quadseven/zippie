"""Build the non-secret recovery payload deterministically from a clean checkout."""

import hashlib
import runpy
import zipfile
from pathlib import Path


def build(target):
    travel = Path(__file__).resolve().parents[2] / "travel"
    platform = travel / "gl-mt3000"
    package = travel / "bond-agent/zippie"
    files = {f"opt/zippie-agent/zippie/{p.name}": p for p in package.glob("*.py")}
    files["etc/init.d/zippie"] = platform / "zippie.init"
    files["usr/bin/zippie"] = platform / "zippie.wrapper"
    for helper in (
        "watchdog",
        "carrying",
        "lan-guard",
        "lan-health",
        "config-snapshot",
        "muster-refresh",
        "drift-check",
    ):
        files[f"etc/zippie/{helper}.sh"] = platform / f"{helper}.sh"
    archive = target / "release.zip"
    with zipfile.ZipFile(archive, "w") as out:
        out.comment = runpy.run_path(str(package / "build.py"))["fingerprint"](
            package
        ).encode()
        for name, path in sorted(files.items()):
            out.writestr(zipfile.ZipInfo(name), path.read_bytes(), zipfile.ZIP_DEFLATED)
    (target / "release.sha256").write_text(
        hashlib.sha256(archive.read_bytes()).hexdigest() + "\n"
    )


def prepare(root):
    import shutil

    here = Path(__file__).resolve().parent
    etc = root / "etc"
    boot = etc / "zippie-boot"
    boot.mkdir(parents=True, exist_ok=True, mode=0o700)
    build(boot)
    for path in (
        here / "recover.py",
        here / "inventory.sh",
        here.parents[1] / "travel/bond-agent/zippie/musterwrt.py",
    ):
        shutil.copyfile(path, boot / path.name)
    unit = etc / "init.d/zippie-recover"
    unit.parent.mkdir(exist_ok=True)
    shutil.copyfile(here / "zippie-recover.init", unit)
    unit.chmod(0o755)
    trigger = etc / "rc.d/S98zippie-recover"
    trigger.parent.mkdir(exist_ok=True)
    if trigger.is_symlink():
        trigger.unlink()
    trigger.symlink_to("../init.d/zippie-recover")
    conf = etc / "sysupgrade.conf"
    lines = conf.read_text().splitlines() if conf.exists() else []
    for path in (
        "/etc/sysupgrade.conf",
        "/etc/zippie/muster/",
        # A returning phone renews with the original console token and keeps
        # its stable discovery identity. Never persist dynamic addresses or leases.
        "/etc/zippie/state/console_token",
        "/etc/zippie/state/device_keys.json",
        "/etc/zippie/state/legs.json",
        "/etc/zippie/state/usage.json",
        "/etc/zippie-boot/",
        "/etc/init.d/zippie-recover",
        "/etc/rc.d/S98zippie-recover",
        "/opt/python/",
        "/usr/bin/python3",
        "/etc/zippie/safe-mode",
        "/etc/zippie/env",
        "/etc/crontabs/root",
    ):
        if path not in lines:
            lines.append(path)
    conf.write_text("\n".join(lines) + "\n")


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser()
    parser.add_argument("directory", type=Path)
    parser.add_argument("--prepare", action="store_true")
    args = parser.parse_args()
    if args.directory.resolve() == Path("/"):
        parser.error("use a disposable staging directory")
    (prepare if args.prepare else build)(args.directory)
