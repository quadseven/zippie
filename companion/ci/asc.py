#!/usr/bin/env python3
"""App Store Connect helper for the TestFlight CI workflow (fastlane-free).

Reads the ASC API key from the environment (ASC_KEY_ID, ASC_ISSUER_ID,
ASC_KEY_P8 = the .p8 PEM contents). Subcommands:

  next-build-number          Print max TestFlight build for the app + 1.
  distribute <build_number>  Wait for that build to finish processing, then add
                             it to the internal "all builds" beta group so it
                             releases to the internal testers' phones.
  set-notes <build_number>   Upsert the build's TestFlight "What to Test" notes
                             (whatsNew) from the TESTFLIGHT_NOTES env var so each
                             build tells testers what changed.
  installed-builds           Print which builds the testers' devices run, and
                             fail when a device is behind a build that was
                             uploaded more than a day ago.

The "Internal All Builds" group has hasAccessToAllBuilds=true, but builds
uploaded outside a distribution step land processed-but-unreleased; adding the
build to the group is what actually pushes it to the testers (learned the hard
way: Xcode Cloud archives uploaded fine yet never reached the phone).
"""

import os
import re
import sys
import time
from collections import Counter
from datetime import datetime, timedelta, timezone

import jwt
import requests

BASE = "https://api.appstoreconnect.apple.com"
APP_ID = os.environ.get("ASC_APP_ID", "6780286800")  # Macchina
# "Internal All Builds" beta group (hasAccessToAllBuilds=true).
GROUP_ID = os.environ.get("ASC_BETA_GROUP_ID", "3fc37752-0cdb-45e7-9fa2-8c753a2b53b6")
# Locale for the "What to Test" notes. ASC requires the build's primary locale.
NOTES_LOCALE = os.environ.get("ASC_BETA_LOCALE", "en-US")
# ASC hard-caps whatsNew at 4000 chars.
NOTES_MAX = 4000
# How long a phone may take to install a build by itself.
INSTALL_LIMIT = timedelta(hours=24)
# One page of testers, at the API's maximum.
TESTER_PAGE = 200
TESTER_STATES = ("NOT_INVITED", "INVITED", "ACCEPTED", "INSTALLED", "REVOKED")


def _token() -> str:
    key_id = os.environ["ASC_KEY_ID"].strip()
    issuer = os.environ["ASC_ISSUER_ID"].strip()
    private_key = os.environ["ASC_KEY_P8"]
    now = int(time.time())
    return jwt.encode(
        {"iss": issuer, "iat": now, "exp": now + 600, "aud": "appstoreconnect-v1"},
        private_key,
        algorithm="ES256",
        headers={"kid": key_id, "typ": "JWT"},
    )


def _headers() -> dict:
    return {"Authorization": f"Bearer {_token()}", "Content-Type": "application/json"}


def _request(
    method: str, path: str, private: bool = False, **kwargs
) -> requests.Response:
    """Call the API. `private` keeps the server's own words out of the log.

    The log of a public repository is public, and an error about a tester can
    quote the tester.
    """
    headers = _headers()
    response = requests.request(
        method, BASE + path, headers=headers, timeout=60, **kwargs
    )
    if 200 <= response.status_code < 300:
        return response

    # The server can echo credentials even in response fields. Redact before
    # truncating so a token at the preview boundary cannot be partially logged.
    authorization = headers["Authorization"]
    credentials = [
        authorization,
        authorization.removeprefix("Bearer "),
        os.environ.get("ASC_KEY_ID", "").strip(),
        os.environ.get("ASC_ISSUER_ID", "").strip(),
        *os.environ.get("ASC_KEY_P8", "").splitlines(),
    ]

    def redact(value: str) -> str:
        for credential in credentials:
            if credential.strip():
                value = value.replace(credential.strip(), "[redacted]")
        return r"\n".join(value.splitlines())

    message = redact(f"App Store Connect HTTP {response.status_code} {method} {path}")
    print(message, file=sys.stderr)
    if private:
        # Not even attached: a traceback or a caller could print the response.
        raise requests.HTTPError(message)
    try:
        payload = response.json()
    except requests.exceptions.JSONDecodeError:
        print(f"  body={redact(response.text)[:500]}", file=sys.stderr)
    else:
        errors = payload.get("errors") if isinstance(payload, dict) else None
        if isinstance(errors, list):
            for error in errors:
                if isinstance(error, dict):
                    fields = (
                        f"{key}={error.get(key, '')}"
                        for key in ("code", "title", "detail")
                    )
                    print(f"  {redact(' '.join(fields))}", file=sys.stderr)

    raise requests.HTTPError(message, response=response)


def _get(path: str, **params) -> dict:
    return _request("GET", path, params=params).json()


def next_build_number() -> int:
    data = _get(
        "/v1/builds",
        **{
            "filter[app]": APP_ID,
            "sort": "-version",
            "limit": 1,
            "fields[builds]": "version",
        },
    )["data"]
    latest = int(data[0]["attributes"]["version"]) if data else 0
    return latest + 1


def _find_build(version: str) -> str | None:
    data = _get(
        "/v1/builds",
        **{
            "filter[app]": APP_ID,
            "filter[version]": version,
            "limit": 1,
            "fields[builds]": "version,processingState",
        },
    )["data"]
    return data[0]["id"] if data else None


def distribute(version: str, timeout_s: int = 1800) -> None:
    """Wait for the build to finish processing, then add it to the group."""
    deadline = time.time() + timeout_s
    build_id = None
    while time.time() < deadline:
        bid = _find_build(version)
        if bid:
            detail = _get(
                f"/v1/builds/{bid}",
                **{"fields[builds]": "processingState"},
            )["data"]["attributes"]["processingState"]
            print(f"build {version}: {detail}", flush=True)
            if detail == "VALID":
                build_id = bid
                break
            if detail in ("INVALID", "FAILED"):
                sys.exit(f"build {version} processed {detail}")
        else:
            print(f"build {version}: not yet visible in App Store Connect", flush=True)
        time.sleep(30)
    if not build_id:
        sys.exit(f"timed out waiting for build {version} to process")

    # The "Internal All Builds" group has hasAccessToAllBuilds=true, so once a
    # build reaches VALID it is auto-added to the group. If that already
    # happened (the build is IN_BETA_TESTING), the explicit add below returns
    # 422 "Cannot add internal group to a build" - which is success, not
    # failure. Check the live state first and treat already-distributed as done.
    def internal_state() -> str:
        return internal_build_state(build_id)

    if internal_state() == "IN_BETA_TESTING":
        print(
            f"build {version} already released to internal testers (auto-added)",
            flush=True,
        )
        return

    try:
        _request(
            "POST",
            f"/v1/betaGroups/{GROUP_ID}/relationships/builds",
            json={"data": [{"type": "builds", "id": build_id}]},
        )
    except requests.HTTPError as error:
        # The all-builds group can refuse assignment while auto-distribution
        # is still processing. Verify the live state after a matching 422.
        response = error.response
        if response is None or response.status_code != 422:
            raise
        if (
            "internal group" not in response.text.lower()
            and internal_state() != "IN_BETA_TESTING"
        ):
            raise

    # A successful assignment also needs verification. Export compliance can
    # still prevent a build from reaching testers after Apple accepts it.
    _require_distributed(build_id, version)


def _require_distributed(build_id: str, version: str) -> None:
    """Fail unless the build really is released to internal testers.

    internalBuildState lags VALID by up to a minute or so, hence the poll rather
    than a single read -- requiring an instant flip is what false-failed build
    113. But "it might flip later" is not a reason to declare success now, which
    is the mistake this replaces.

    MISSING_EXPORT_COMPLIANCE is called out by name because it is silent,
    common, and not a code problem: the build is fine and simply may not be
    distributed until the encryption declaration exists. Saying so beats a
    generic timeout that sends someone into the build logs.
    """
    deadline = time.time() + 300
    state = ""
    while time.time() < deadline:
        state = internal_build_state(build_id)
        if state == "IN_BETA_TESTING":
            print(f"build {version} confirmed released to internal testers", flush=True)
            return
        if state == "MISSING_EXPORT_COMPLIANCE":
            sys.exit(
                f"build {version} cannot be distributed: MISSING_EXPORT_COMPLIANCE. "
                "Set ITSAppUsesNonExemptEncryption in the app Info.plist, or "
                "declare usesNonExemptEncryption on the build."
            )
        print(f"build {version}: internalBuildState={state}, waiting", flush=True)
        time.sleep(15)
    sys.exit(
        f"build {version} was NOT released to internal testers "
        f"(internalBuildState={state!r} after 5 minutes)"
    )


def internal_build_state(build_id: str) -> str:
    d = _get(
        f"/v1/builds/{build_id}/buildBetaDetail",
        **{"fields[buildBetaDetails]": "internalBuildState"},
    )["data"]
    return d["attributes"].get("internalBuildState", "")


def _build_number(value: object) -> int | None:
    """A build number, or None for anything else, which is never printed.

    A device names its version and then its build, as in "1.2.3 (45)": the run of
    2026-12-28T22:46Z showed that form for all four. A bare number is read too.
    """
    text = value if isinstance(value, str) else ""
    found = re.fullmatch(
        r"(?:[0-9]+(?:\.[0-9]+){0,3} \(([0-9]{1,9})\)|([0-9]{1,9}))", text
    )
    return int(found[1] or found[2]) if found else None


def _form(value: object) -> str:
    """The shape of a value, every digit shown as 9 and every letter as a:
    the log can prove what Apple sends without a value, a name, or an
    address of anyone leaving it."""
    return "".join(
        "9" if ch.isdigit() else "a" if ch.isalpha() else ch for ch in str(value)
    )


def _installed() -> tuple[Counter, Counter, int, list[str]]:
    """What the testers' devices run: devices by build, testers by state, the
    number of devices whose build could not be read, and one masked line of
    evidence per unreadable device.

    The devices ride in the tester's attributes. Asks only
    for the state and the devices, never for a name or an address, and
    returns only numbers, known states, and masked forms: an unreadable
    device leaves the shape of its appBuildVersion (digits as 9, letters as
    a, cut at 20 signs) or "missing", beside its key names - a key name
    itself shows only when it is letters alone, one to thirty of them, and
    any other key leaves only as a count - never a value, a model, or a
    state outside the known ones.
    """
    answer = _request(
        "GET",
        "/v1/betaTesters",
        private=True,
        params={
            "filter[apps]": APP_ID,
            "fields[betaTesters]": "state,appDevices",
            "limit": TESTER_PAGE,
        },
    ).json()
    if answer.get("links", {}).get("next"):
        sys.exit("installed-builds: more testers than one page, so this is incomplete")
    builds: Counter = Counter()
    states: Counter = Counter()
    unread = 0
    evidence: list[str] = []
    for tester in answer["data"]:
        facts = tester.get("attributes") or {}
        state = facts.get("state")
        states[state if state in TESTER_STATES else "UNKNOWN"] += 1
        devices = facts.get("appDevices") or []
        for device in devices if isinstance(devices, list) else [None]:
            # Anything of another shape is a device whose build cannot be read.
            shape = device if isinstance(device, dict) else {}
            value = shape.get("appBuildVersion")
            number = _build_number(value)
            if number is None:
                unread += 1
                # A key name shows only when it is letters alone, one to
                # thirty of them; anything else could name a device or a
                # person, so it leaves only as a count.
                names = [
                    key
                    for key in sorted(str(key) for key in shape)
                    if re.fullmatch(r"[A-Za-z]{1,30}", key)
                ]
                others = len(shape) - len(names)
                parts = names + ([f"other keys: {others}"] if others else [])
                keys = ",".join(parts) or "none"
                shown = "missing"
                if value is not None and value != "":
                    shown = _form(value)[:20]
                evidence.append(
                    f"unread device: appBuildVersion form {shown}, keys {keys}"
                )
            else:
                builds[number] += 1
    return builds, states, unread, evidence


def _store_builds() -> dict[int, dict]:
    """The newest 200 builds the store lists, by number, whatever their state."""
    data = _get(
        "/v1/builds",
        **{
            "filter[app]": APP_ID,
            "sort": "-uploadedDate",
            "limit": 200,
            "fields[builds]": "version,uploadedDate,processingState,expired",
        },
    )["data"]
    numbered = ((_build_number(b["attributes"]["version"]), b) for b in data)
    return {n: b["attributes"] for n, b in numbered if n is not None}


def _due_build(store: dict[int, dict], now: datetime) -> int | None:
    """The newest usable build that every phone has had INSTALL_LIMIT to install."""
    old_enough = [
        number
        for number, build in store.items()
        if build["processingState"] == "VALID"
        and build["expired"] is False
        and datetime.fromisoformat(build["uploadedDate"]) <= now - INSTALL_LIMIT
    ]
    return max(old_enough, default=None)


def installed_builds(now: datetime | None = None) -> None:
    """Print the installed builds with one masked evidence line per unreadable
    device; exit non-zero when a device is behind."""
    builds, states, unread, evidence = _installed()
    for state in sorted(states):
        print(f"testers {state}: {states[state]}")
    for line in evidence:
        print(line)
    store = _store_builds() if builds else {}
    # A number the store does not list is no build of ours, whatever it looks like.
    unknown = sum(builds.pop(number) for number in set(builds) - set(store))
    if unknown:
        print(f"build not in the store: {unknown} device(s)")
        unread += unknown
    for number in sorted(builds, reverse=True):
        print(f"build {number}: installed on {builds[number]} device(s)")
    if unread:
        print(f"build unreadable: {unread} device(s)")
    if not builds:
        sys.exit("installed-builds: no device reports a build")
    due = _due_build(store, now or datetime.now(timezone.utc))
    if due is None:
        print("no build is old enough to be due yet")
        return
    print(f"build {due} is the newest one that is due")
    behind = sum(count for number, count in builds.items() if number < due)
    if behind or unread:
        sys.exit(
            f"installed-builds: {behind} device(s) behind build {due}, "
            f"{unread} device(s) unreadable"
        )


def _clean_notes(raw: str) -> str:
    """Turn a git commit message into something readable on a PHONE.

    A commit body is hard-wrapped at ~72 columns for terminals and `git log`.
    TestFlight renders it in a narrow, variable-width column and wraps it
    AGAIN, so every one of those hard breaks becomes a ragged mid-sentence
    newline. The result is technically the right words in an unreadable shape.

    So: unwrap. Paragraphs (blank-line separated) become single long lines and
    let the phone do the wrapping. Lines that were deliberately structured -
    list items, indented continuations - are left alone, because re-flowing a
    numbered list into prose destroys the one thing that made it scannable.

    Also drops the conventional-commit prefix from the subject: "fix(zippie
    companion): " is meaningful in a git log and noise to a tester looking at
    a phone.
    """
    drop_prefixes = (
        "Co-Authored-By:",
        "Co-authored-by:",
        "Claude-Session:",
        "Generated with",
        "Signed-off-by:",
        # Provenance trailers: real and useful in the repo, meaningless here.
        "AI-REVIEW(",
        "Refs ",
        "Part of ",
        "Closes ",
    )
    lines = [
        ln
        for ln in raw.splitlines()
        if not any(ln.strip().startswith(p) for p in drop_prefixes)
    ]

    out: list[str] = []
    buf: list[str] = []

    def flush() -> None:
        if buf:
            out.append(" ".join(x.strip() for x in buf))
            buf.clear()

    def is_item(t: str) -> bool:
        return t[:2] in ("- ", "* ") or (t[:1].isdigit() and t[1:3] in (". ", ") "))

    in_item = False
    for ln in lines:
        stripped = ln.strip()
        if not stripped:
            flush()
            in_item = False
            if out and out[-1] != "":
                out.append("")
            continue
        if is_item(stripped):
            # A new item ends the previous one. The item and every indented
            # continuation under it become ONE line, so the list keeps its shape
            # while each entry wraps naturally on a narrow screen.
            flush()
            in_item = True
            buf.append(stripped)
            continue
        if in_item and ln[:1].isspace():
            buf.append(stripped)
            continue
        # Ordinary prose. An indented line that is NOT under a list item is
        # left as-is: someone indented it deliberately.
        if ln[:1].isspace():
            flush()
            in_item = False
            out.append(ln.rstrip())
            continue
        if in_item:
            flush()
            in_item = False
        buf.append(stripped)
    flush()

    text = "\n".join(out).strip()
    # "fix(scope): summary" -> "Summary". The scope is for the repo, not a phone.
    if "\n" in text or text:
        first, _, rest = text.partition("\n")
        if ":" in first:
            head, _, tail = first.partition(":")
            if len(head) < 40 and "(" in head or head.islower():
                first = tail.strip()
                if first:
                    first = first[0].upper() + first[1:]
        text = first + ("\n" + rest if rest else "")
    return text[:NOTES_MAX]


def set_notes(version: str) -> None:
    """Upsert the build's en-US betaBuildLocalization whatsNew from env."""
    notes = _clean_notes(os.environ.get("TESTFLIGHT_NOTES", ""))
    if not notes:
        print("set-notes: TESTFLIGHT_NOTES empty after cleaning; skipping", flush=True)
        return
    build_id = _find_build(version)
    if not build_id:
        sys.exit(f"set-notes: build {version} not found in App Store Connect")

    # One localization per locale already exists once the build is visible; PATCH
    # it if present, else POST a fresh one related to the build.
    existing = _get(
        f"/v1/builds/{build_id}/betaBuildLocalizations",
        **{"fields[betaBuildLocalizations]": "locale", "limit": 50},
    )["data"]
    loc_id = next(
        (d["id"] for d in existing if d["attributes"].get("locale") == NOTES_LOCALE),
        None,
    )
    if loc_id:
        _request(
            "PATCH",
            f"/v1/betaBuildLocalizations/{loc_id}",
            json={
                "data": {
                    "type": "betaBuildLocalizations",
                    "id": loc_id,
                    "attributes": {"whatsNew": notes},
                }
            },
        )
    else:
        _request(
            "POST",
            "/v1/betaBuildLocalizations",
            json={
                "data": {
                    "type": "betaBuildLocalizations",
                    "attributes": {"locale": NOTES_LOCALE, "whatsNew": notes},
                    "relationships": {
                        "build": {"data": {"type": "builds", "id": build_id}}
                    },
                }
            },
        )
    print(f"set-notes: wrote {len(notes)} chars to build {version}", flush=True)


def main() -> None:
    if len(sys.argv) < 2:
        sys.exit(
            "usage: asc.py {next-build-number|distribute <version>"
            "|set-notes <version>|installed-builds}"
        )
    cmd = sys.argv[1]
    if cmd == "next-build-number":
        print(next_build_number())
    elif cmd == "installed-builds":
        installed_builds()
    elif cmd == "distribute":
        if len(sys.argv) < 3:
            sys.exit("usage: asc.py distribute <version>")
        distribute(sys.argv[2])
    elif cmd == "set-notes":
        if len(sys.argv) < 3:
            sys.exit("usage: asc.py set-notes <version>")
        set_notes(sys.argv[2])
    else:
        sys.exit(f"unknown command: {cmd}")


if __name__ == "__main__":
    main()
