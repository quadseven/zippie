"""The console write token comes from muster policy (#650).

The 2026-12-20 incident: a firmware upgrade wiped the router's state file,
the agent minted itself a fresh console write token on the next write, and
every managed phone leg read 401 until somebody set the file by hand.
Policy may now name the token in the app-config that already carries the
bond keys: `set zippie.datapath console.token <token>`. The refresh writes
it to the file the console reads - atomically, at 0600 - under its OWN
validation (a console token is `secrets.token_urlsafe` output, nothing like
the 44-character base64 a WireGuard key is), and repairs it on drift even
on a poll where the bond keys are unchanged - the wipe that lost the token
did not change the bond keys, so a sync tied to them never ran. Without the
key the local token stands. The token never reaches a log or a summary.
"""

from __future__ import annotations

import json
import logging
import stat
from pathlib import Path

import pytest

from zippie import musterwrt
from zippie.dynamic import RELAY_FILE

GOOD = "cMkhUCDaGTjInWtCEG8TpMRo40f5BimY1IWKZ18rmmc="
OTHER = "A" * 43 + "="
# The shape `secrets.token_urlsafe(24)` produces: 32 urlsafe characters.
TOKEN = "KjF3k8QpZm2wRv7NsXbTyHgLcAd0eU9i"
TOKEN_LINE = f"set {musterwrt.DATAPATH_SUBJECT} console.token {TOKEN}"


def app_config(*lines: str) -> dict:
    return {"app-config": "\n".join(lines) + "\n"}


def datapath_line(key: str, value: str) -> str:
    return f"set {musterwrt.DATAPATH_SUBJECT} {key} {value}"


def _refresh(tmp_path: Path, monkeypatch, files: dict) -> str:
    monkeypatch.setattr(musterwrt, "fetch_configuration", lambda *a, **k: (files, "rev1"))
    return musterwrt.refresh(
        "https://m.invalid",
        tmp_path / "k.pem",
        "cert",
        tmp_path / "keys.json",
        tmp_path / "bond.key",
    )


def test_the_policy_token_lands_in_the_file_the_console_reads(tmp_path, monkeypatch):
    outcome = _refresh(
        tmp_path, monkeypatch, app_config(datapath_line("key.current", GOOD), TOKEN_LINE)
    )
    token_file = tmp_path / "state" / "console_token"
    assert token_file.read_text() == TOKEN, "the token was appended to or truncated"
    assert stat.S_IMODE(token_file.stat().st_mode) == 0o600
    assert "updated" in outcome
    assert TOKEN not in outcome, "the token itself reached the summary line"
    assert musterwrt._digest(TOKEN) in outcome


def test_an_unchanged_token_is_not_rewritten(tmp_path, monkeypatch):
    """A file whose mtime moves on every poll teaches an operator reading
    `ls -l` that something rotated when it did not - the same argument the
    bond key makes for its own unchanged path."""
    _refresh(tmp_path, monkeypatch, app_config(datapath_line("key.current", GOOD), TOKEN_LINE))
    token_file = tmp_path / "state" / "console_token"
    stamp = token_file.stat().st_mtime_ns
    outcome = _refresh(
        tmp_path, monkeypatch, app_config(datapath_line("key.current", GOOD), TOKEN_LINE)
    )
    assert "unchanged" in outcome
    assert token_file.stat().st_mtime_ns == stamp


def test_the_token_is_repaired_even_when_the_bond_keys_are_unchanged(tmp_path, monkeypatch):
    """The 2026-12-20 incident's second half. The wipe that lost the token
    left the bond keys alone, so a repair tied to a key rotation never ran.
    The token sync runs before the unchanged short-circuit and repairs both
    the content and the mode, and the summary names it by digest."""
    _refresh(tmp_path, monkeypatch, app_config(datapath_line("key.current", GOOD), TOKEN_LINE))
    token_file = tmp_path / "state" / "console_token"
    token_file.write_text("truncated-by-the-wipe")
    token_file.chmod(0o644)
    outcome = _refresh(
        tmp_path, monkeypatch, app_config(datapath_line("key.current", GOOD), TOKEN_LINE)
    )
    assert token_file.read_text() == TOKEN
    assert stat.S_IMODE(token_file.stat().st_mode) == 0o600
    assert "unchanged" in outcome, "the bond keys themselves were not rewritten"
    assert musterwrt._digest(TOKEN) in outcome, "the repair went unmentioned"


def test_without_the_key_the_local_token_stands(tmp_path, monkeypatch):
    token_file = tmp_path / "state" / "console_token"
    token_file.parent.mkdir(parents=True)
    token_file.write_text("locally-minted-token")
    outcome = _refresh(tmp_path, monkeypatch, app_config(datapath_line("key.current", GOOD)))
    assert token_file.read_text() == "locally-minted-token"
    assert musterwrt._digest("locally-minted-token") not in outcome


def test_an_unknown_key_is_still_refused(tmp_path, monkeypatch):
    """console.token joins the closed set; a typo of it does not come in with
    it. An open set in the one file that carries credentials is a remote
    write primitive over whatever else lives in keys.json."""
    with pytest.raises(musterwrt.Refused) as refused:
        _refresh(
            tmp_path,
            monkeypatch,
            app_config(datapath_line("key.current", GOOD), datapath_line("console.tokn", TOKEN)),
        )
    assert "console.tokn" in str(refused.value)


def test_a_bad_token_refuses_before_anything_is_written(tmp_path, monkeypatch):
    """The one-bad-line doctrine the bond keys keep: half an applied policy
    is the state this module exists to prevent, so a token that fails its
    own shape refuses the whole refresh and the cache stands."""
    for bad in ("<console-token>", "has a space inside", "short"):
        with pytest.raises(musterwrt.Refused):
            _refresh(
                tmp_path,
                monkeypatch,
                app_config(datapath_line("key.current", GOOD), datapath_line("console.token", bad)),
            )
        assert not (tmp_path / "bond.key").exists()
        assert not (tmp_path / "state" / "console_token").exists()


def test_the_token_never_reaches_the_log(tmp_path, monkeypatch, caplog):
    with caplog.at_level(logging.DEBUG, logger=musterwrt.log.name):
        outcome = _refresh(
            tmp_path, monkeypatch, app_config(datapath_line("key.current", GOOD), TOKEN_LINE)
        )
    assert all(TOKEN not in record.getMessage() for record in caplog.records)
    assert TOKEN not in outcome


def test_the_delivered_token_is_what_the_agent_reads(tmp_path, monkeypatch):
    """The file the refresh writes is the file `BondAgent.console_token`
    reads: same name, under the same state_dir muster-refresh.sh already
    targets, and a token with no trailing newline survives the reader's
    strip."""
    _refresh(tmp_path, monkeypatch, app_config(datapath_line("key.current", GOOD), TOKEN_LINE))
    assert musterwrt.CONSOLE_TOKEN_FILE == "console_token"
    assert not json.loads((tmp_path / "keys.json").read_text())["datapath"].get("console_token"), (
        "the token leaked into keys.json, the record that is not the secret"
    )
    # The reader strips trailing whitespace either way; nothing appended here.
    assert (tmp_path / "state" / "console_token").read_text() == TOKEN


def _roster(announce_token: str) -> str:
    return json.dumps([{"name": "phone-a", "listen_port": 51999, "announce_token": announce_token}])


def _written(tmp_path: Path) -> list[str]:
    return sorted(str(p.relative_to(tmp_path)) for p in tmp_path.rglob("*") if p.is_file())


def test_a_console_token_equal_to_an_announce_token_is_refused(tmp_path, monkeypatch):
    """An announce token renews one phone's own leg; the console token guards
    every console write. The roster is compared by what it means, so a JSON
    escape in it changes nothing."""
    plain = _roster(TOKEN)
    escaped = plain.replace("KjF3", "\\u004bjF3", 1)
    assert TOKEN not in escaped
    for roster in (plain, escaped):
        files = app_config(datapath_line("key.current", GOOD), TOKEN_LINE)
        files["relay-roster"] = roster
        with pytest.raises(musterwrt.Refused, match="console.token") as refused:
            _refresh(tmp_path, monkeypatch, files)
        assert TOKEN not in str(refused.value)
        assert _written(tmp_path) == []


def test_a_console_token_that_is_part_of_an_announce_token_is_accepted(tmp_path, monkeypatch):
    files = app_config(datapath_line("key.current", GOOD), TOKEN_LINE)
    files["relay-roster"] = _roster("x" + TOKEN + "y")
    _refresh(tmp_path, monkeypatch, files)
    assert (tmp_path / "state" / "console_token").read_text() == TOKEN


def test_a_roster_that_cannot_be_read_writes_nothing(tmp_path, monkeypatch):
    files = app_config(datapath_line("key.current", GOOD), TOKEN_LINE)
    files["relay-roster"] = "[{"
    with pytest.raises(musterwrt.Refused, match="invalid managed relay roster"):
        _refresh(tmp_path, monkeypatch, files)
    assert _written(tmp_path) == []


def test_a_bond_key_is_refused_as_the_console_token(tmp_path, monkeypatch):
    for key in ("key.current", "key.previous"):
        lines = {"key.current": GOOD, "key.previous": OTHER}
        with pytest.raises(musterwrt.Refused, match="console.token") as refused:
            _refresh(
                tmp_path,
                monkeypatch,
                app_config(
                    *(datapath_line(name, value) for name, value in lines.items()),
                    datapath_line("console.token", lines[key]),
                ),
            )
        assert lines[key] not in str(refused.value)
        assert _written(tmp_path) == []


def test_a_console_token_that_will_not_write_does_not_stop_a_key_rotation(tmp_path, monkeypatch):
    """The bond key is the router's only uplink, so it lands first. The failure
    is reported and the next poll writes the token."""
    _refresh(tmp_path, monkeypatch, app_config(datapath_line("key.current", GOOD)))
    blocked = tmp_path / "state" / "console_token"
    blocked.mkdir(parents=True)  # a file cannot be renamed over a directory
    files = app_config(datapath_line("key.current", OTHER), TOKEN_LINE)
    with pytest.raises(musterwrt.Refused, match="console.token could not be written") as refused:
        _refresh(tmp_path, monkeypatch, files)
    assert (tmp_path / "bond.key").read_text() == OTHER
    assert "updated (revision rev1" in str(refused.value)
    assert TOKEN not in str(refused.value)
    assert [p.name for p in blocked.parent.iterdir()] == ["console_token"]

    blocked.rmdir()
    assert _refresh(tmp_path, monkeypatch, files).startswith("unchanged")
    assert blocked.read_text() == TOKEN


def test_a_console_token_file_that_is_not_text_is_repaired(tmp_path, monkeypatch):
    path = tmp_path / "state" / "console_token"
    path.parent.mkdir(parents=True)
    path.write_bytes(b"\xff\xfe\x00damaged")
    _refresh(tmp_path, monkeypatch, app_config(datapath_line("key.current", GOOD), TOKEN_LINE))
    assert path.read_text() == TOKEN


def _policy(key: str, *lines: str, roster: str | None = None) -> dict:
    files = app_config(datapath_line("key.current", key), *lines)
    if roster is not None:
        files["relay-roster"] = roster
    return files


def test_a_bond_key_file_that_is_not_text_is_repaired(tmp_path, monkeypatch):
    _refresh(tmp_path, monkeypatch, _policy(GOOD))
    (tmp_path / "bond.key").write_bytes(b"\xff\xfe\x00damaged")
    assert _refresh(tmp_path, monkeypatch, _policy(GOOD)).startswith("updated")
    assert (tmp_path / "bond.key").read_text() == GOOD


def test_a_roster_file_that_is_not_text_is_repaired_and_the_key_lands(tmp_path, monkeypatch):
    path = tmp_path / "state" / RELAY_FILE
    path.parent.mkdir(parents=True)
    path.write_bytes(b"\xff\xfe\x00damaged")
    roster = _roster("a" * 32)
    _refresh(tmp_path, monkeypatch, _policy(GOOD, roster=roster))
    assert (tmp_path / "bond.key").read_text() == GOOD
    assert path.read_text() == roster


def test_a_roster_that_will_not_write_stops_neither_the_key_nor_the_token(tmp_path, monkeypatch):
    _refresh(tmp_path, monkeypatch, _policy(GOOD))
    blocked = tmp_path / "state" / RELAY_FILE
    blocked.mkdir(parents=True)  # a file cannot be renamed over a directory
    roster = _roster("a" * 32)
    files = _policy(OTHER, TOKEN_LINE, roster=roster)
    with pytest.raises(musterwrt.Refused, match="relay-roster could not be written") as refused:
        _refresh(tmp_path, monkeypatch, files)
    assert (tmp_path / "bond.key").read_text() == OTHER
    assert (tmp_path / "state" / "console_token").read_text() == TOKEN
    assert "updated (revision rev1" in str(refused.value)
    assert "a" * 32 not in str(refused.value)

    blocked.rmdir()
    assert _refresh(tmp_path, monkeypatch, files).startswith("unchanged")
    assert blocked.read_text() == roster


def test_a_bad_roster_writes_nothing_when_policy_names_no_token(tmp_path, monkeypatch):
    with pytest.raises(musterwrt.Refused, match="invalid managed relay roster"):
        _refresh(tmp_path, monkeypatch, _policy(GOOD, roster="[{"))
    assert _written(tmp_path) == []
