"""Check a signed release APK and publish it as a GitHub release.

    publish-release.py check <dir>     read the one APK in <dir>, write its
                                       .sha256 and .json beside it
    publish-release.py publish <dir>   create the release from those files and
                                       the attestation in $ATTESTATION_BUNDLE

Run by the `publish` job of app.companion-android.release.yml. That job is handed
the APK by the job that signed it and trusts nothing it is told about it: the
package, the version and the signer are read out of the file, and the digest is
compared with the one the signing job computed.

WHY IT REFUSES AN OLDER VERSION. A release run can be started again days later,
and the reader on the device side takes the newest release. A version that is not
higher than every release so far is therefore not published at all.

Stdlib only.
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

CI_DIR = Path(__file__).resolve().parent
PACKAGE = "app.zippie.companion"
TAG_PREFIX = "companion-android-"
# The last build released by hand (version 516), before releases had tags. The
# first tagged release is compared with it.
LAST_BY_HAND = "7c98573c1dc96e9b888e28fce552f8b6a9c74858"
# What a phone's managed settings mean to the app: the settings it declares, the
# code that reads them, and the rules for reaching and trusting the console. A
# change here can need a change in the device policy before the build works.
_XML = "companion-android/app/src/main/res/xml/"
_KOTLIN = "companion-android/app/src/main/java/app/zippie/companion/"
SETTINGS_FILES = (
    _XML + "app_restrictions.xml",
    _XML + "network_security_config.xml",
    _KOTLIN + "AndroidManagedConfig.kt",
    _KOTLIN + "ConsoleTlsPin.kt",
    _KOTLIN + "ManagedConfig.kt",
    _KOTLIN + "RelayConfiguration.kt",
)
# Changes to those files that need no setting after all, each with what was read, why,
# and who read it beside the author: under the version of a past release that said True,
# whose own record stays as signed, or under READ_AHEAD for the release still to come.
SETTINGS_READ = CI_DIR / "settings-read.json"
READ_AHEAD = "next"
GH_TIMEOUT_S = 300


class Refused(Exception):
    """The APK is not one this job may publish."""


def pinned_signer() -> str:
    """The fleet certificate, from the one place that states it."""
    script = (CI_DIR / "build-signed-apk.sh").read_text(encoding="utf-8")
    found = re.findall(r'^FLEET_SIGNER_SHA256="([0-9a-f]{64})"$', script, re.M)
    if len(found) != 1:
        raise Refused("build-signed-apk.sh does not pin exactly one fleet signer")
    return found[0]


def read_facts(apk: Path) -> dict:
    """Package, version and signer, out of the file itself."""
    result = subprocess.run(
        [sys.executable, str(CI_DIR / "apk-facts.py"), "--json", str(apk)],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    if result.returncode != 0:
        raise Refused(f"cannot read the APK: {result.stderr.strip()}")
    return json.loads(result.stdout)


def judge(
    facts: dict, sha256: str, built_sha256: str, commit: str, signer: str
) -> None:
    """Raise Refused unless these facts describe this commit's release build."""
    if sha256 != built_sha256:
        raise Refused(
            f"the file is {sha256}, the signing job built {built_sha256 or 'nothing'}"
        )
    if facts.get("package") != PACKAGE:
        raise Refused(f"the package is {facts.get('package')}, not {PACKAGE}")
    # The certificate, never the name: a build called TESTKEY in three places has
    # reached a phone before. This is what keeps a throwaway build out.
    if facts.get("signerSha256") != signer or "extraSigners" in facts:
        raise Refused(f"signed by {facts.get('signerSha256')}, not only by {signer}")
    code, name = facts.get("versionCode"), str(facts.get("versionName"))
    label = re.search(r"-(\d+)-([0-9a-f]{7,40})$", name)
    if (
        not label
        or label.group(1) != str(code)
        or not commit.startswith(label.group(2))
    ):
        raise Refused(f"version {name} ({code}) is not a build of {commit}")


def beside(apk: Path, ending: str) -> Path:
    """The file next to the APK. Not with_suffix: the version has dots in it."""
    return apk.with_name(apk.name + ending)


def newest_release() -> int:
    """The highest version code released so far, or 0."""
    repo = os.environ["GITHUB_REPOSITORY"]
    published = ".[] | select(.draft | not) | .tag_name"
    tags = gh("api", "--paginate", f"repos/{repo}/releases", "--jq", published)
    return max(released_codes(tags.split()), default=0)


def git_lines(repo: Path, *args: str) -> list[str]:
    done = subprocess.run(
        ["git", *args],
        check=True,
        stdout=subprocess.PIPE,
        text=True,
        cwd=repo,
        timeout=GH_TIMEOUT_S,
    )
    return done.stdout.split()


def settings_commits(base: str, commit: str, repo: Path) -> set[tuple[str, str]]:
    """Each commit after `base`, up to `commit`, with each settings file it touched.

    Commits and not the net difference: a change that was taken back again is
    still one a person should look at.
    """
    return {
        (found, path)
        for path in SETTINGS_FILES
        # From the root, because the paths are.
        for found in git_lines(repo, "rev-list", f"{base}..{commit}", "--", f":/{path}")
    }


def release_ref(code: int) -> str:
    return f"refs/tags/{TAG_PREFIX}{code}" if code else LAST_BY_HAND


def signed_off(entry: dict) -> bool:
    return bool(entry["why"].strip() and entry["second_reader"].strip())


def changes_named(entry: dict) -> set[tuple[str, str]]:
    return {(one["commit"], one["file"]) for one in entry["changes"]}


def needs_device_settings(
    commit: str, newest: int, repo: Path, path: Path = SETTINGS_READ
) -> bool:
    """Whether the device policy may have to change before a phone takes this build.

    The device side stops at True, and treats a release without the field as True.
    A person can set it on a run by hand, and cannot unset it there. Only a change
    that was read ahead, by its full commit and file, does not count.
    """
    if os.environ.get("NEEDS_DEVICE_SETTINGS") == "true":
        return True
    ahead = json.loads(path.read_text(encoding="utf-8")).get(READ_AHEAD)
    read = changes_named(ahead) if ahead and signed_off(ahead) else set()
    return bool(settings_commits(release_ref(newest), commit, repo) - read)


def settings_read(repo: Path, path: Path = SETTINGS_READ) -> list[int]:
    """The past releases a phone may pass over without a new device setting.

    An entry counts only when it names every commit and settings file of its
    release, so one that overlooked a file changes nothing: the phone stops there
    as before. This never lowers the field of the release being built.
    """
    codes = released_codes(git_lines(repo, "tag", "--list", f"{TAG_PREFIX}*"))
    counted = []
    for version, entry in json.loads(path.read_text(encoding="utf-8")).items():
        if version == READ_AHEAD:
            continue
        code = int(version)
        named = changes_named(entry)
        before = max((c for c in codes if c < code), default=0)
        if (
            code in codes
            and named
            and named == settings_commits(release_ref(before), release_ref(code), repo)
            and signed_off(entry)
        ):
            counted.append(code)
        else:
            sys.stderr.write(
                f"::warning::{path.name}: the entry {code} does not count\n"
            )
    return sorted(counted)


def check(folder: Path) -> Path:
    apks = sorted(folder.glob("*.apk"))
    if len(apks) != 1:
        raise Refused(f"expected one APK in {folder}, found {len(apks)}")
    apk = apks[0]
    sha256 = hashlib.sha256(apk.read_bytes()).hexdigest()
    commit = os.environ["GITHUB_SHA"]
    facts = read_facts(apk)
    judge(facts, sha256, os.environ.get("BUILT_SHA256", ""), commit, pinned_signer())
    record = {
        "file": apk.name,
        "sha256": sha256,
        "package": facts["package"],
        "versionCode": facts["versionCode"],
        "versionName": facts["versionName"],
        "signerSha256": facts["signerSha256"],
        "commit": commit,
        "needs_device_settings": needs_device_settings(
            commit, newest_release(), CI_DIR
        ),
        "settings_read": settings_read(CI_DIR),
    }
    beside(apk, ".sha256").write_text(f"{sha256}  {apk.name}\n", encoding="ascii")
    beside(apk, ".json").write_text(
        json.dumps(record, indent=2) + "\n", encoding="ascii"
    )
    print(json.dumps(record, indent=2))
    return apk


def released_codes(tags: list[str]) -> list[int]:
    codes = [re.fullmatch(re.escape(TAG_PREFIX) + r"(\d+)", tag) for tag in tags]
    return [int(m.group(1)) for m in codes if m]


def gh(*args: str) -> str:
    """Run gh. A failure raises, with gh's own words already on stderr."""
    return subprocess.run(
        ["gh", *args],
        check=True,
        stdout=subprocess.PIPE,
        text=True,
        timeout=GH_TIMEOUT_S,
    ).stdout


def notes(record: dict, repo: str) -> str:
    return (
        f"Zippie Companion for Android {record['versionName']}, "
        f"built from {record['commit']}.\n\n"
        f"- APK SHA-256: `{record['sha256']}`\n"
        f"- Signer SHA-256: `{record['signerSha256']}`\n\n"
        "Check where it came from:\n\n"
        "```\n"
        f"gh attestation verify {record['file']} --repo {repo} \\\n"
        f"  --signer-workflow {repo}/.github/workflows/app.companion-android.release.yml \\\n"
        "  --source-ref refs/heads/main\n"
        "```\n"
    )


def attestation(apk: Path) -> Path:
    """The APK's provenance bundle, copied to the name the device side looks for.

    That side refuses a release without it, so a release is never made without it.
    """
    bundle = Path(os.environ.get("ATTESTATION_BUNDLE", ""))
    if not bundle.is_file() or not bundle.stat().st_size:
        raise Refused("the attest step left no attestation bundle")
    return Path(shutil.copyfile(bundle, beside(apk, ".sigstore.json")))


def publish(folder: Path) -> None:
    records = sorted(folder.glob("*.apk.json"))
    if len(records) != 1:
        raise Refused(f"expected one checked build in {folder}, found {len(records)}")
    record = json.loads(records[0].read_text(encoding="ascii"))
    repo = os.environ["GITHUB_REPOSITORY"]
    code = record["versionCode"]
    newest = newest_release()
    if code <= newest:
        raise Refused(f"version code {code} is not higher than the released {newest}")
    apk = folder / record["file"]
    text = folder / "notes.md"
    text.write_text(notes(record, repo), encoding="ascii")
    options = {
        "--repo": repo,
        "--target": record["commit"],
        "--title": f"Android companion {record['versionName']}",
        "--notes-file": str(text),
    }
    files = [apk, beside(apk, ".sha256"), records[0], attestation(apk)]
    # gh creates a draft, uploads the files and only then publishes, so nobody
    # reads a release that has no APK yet.
    gh(
        "release",
        "create",
        f"{TAG_PREFIX}{code}",
        "--latest",
        *(part for option in options.items() for part in option),
        *map(str, files),
    )
    print(f"published {TAG_PREFIX}{code}, SHA-256 {record['sha256']}")


def main(argv: list[str]) -> int:
    if len(argv) != 2 or argv[0] not in ("check", "publish"):
        sys.stderr.write("usage: publish-release.py check|publish <dir>\n")
        return 2
    folder = Path(argv[1])
    try:
        if argv[0] == "publish":
            publish(folder)
            return 0
        apk = check(folder)
    except Refused as why:
        sys.stderr.write(f"::error::not published: {why}\n")
        return 1
    output = os.environ.get("GITHUB_OUTPUT")
    if output:
        with open(output, "a", encoding="utf-8") as fh:
            fh.write(f"apk={apk}\nrecord={beside(apk, '.json')}\n")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
