"""Run only against a disposable root. Never contact a router."""

import subprocess
from pathlib import Path

import pytest

SOURCE = Path(__file__).resolve().parents[3] / "scripts/router-recovery"


def test_upgrade_inventory(tmp_path):
    inventory = tmp_path / "inventory"
    paths = [
        "etc/zippie/muster/device.crt",
        "etc/zippie/muster/device.key",
        "etc/init.d/zippie-recover",
        "etc/rc.d/S98zippie-recover",
        "etc/zippie-boot/recover.py",
        "etc/zippie-boot/musterwrt.py",
        "etc/zippie-boot/base",
        "etc/zippie-boot/release.zip",
        "etc/zippie-boot/release.sha256",
        "opt/python/bin/python3",
        "opt/python/lib/required.so",
        "usr/bin/python3",
        "etc/sysupgrade.conf",
    ]
    for name in paths:
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.touch()
    for missing in [None, *paths]:
        inventory.write_text("".join(f"/{p}\n" for p in paths if p != missing))
        result = subprocess.run(
            ["sh", str(SOURCE / "inventory.sh"), str(tmp_path), str(inventory)],
            capture_output=True,
        )
        assert (result.returncode == 0) == (missing is None), missing


@pytest.fixture
def boot(tmp_path, monkeypatch):
    import base64
    import json
    import os
    import sys

    monkeypatch.syspath_prepend(str(SOURCE))
    from zippie import musterwrt

    monkeypatch.setitem(sys.modules, "musterwrt", musterwrt)
    import recover

    root = tmp_path
    directory = root / "etc/zippie-boot"
    directory.mkdir(parents=True)
    subprocess.run([sys.executable, str(SOURCE / "release.py"), str(directory)], check=True)
    directory.joinpath("base").write_text("https://example.com")
    identity = root / "etc/zippie/muster"
    identity.mkdir(parents=True)
    identity.joinpath("device.crt").write_text("fixture")
    config = b'[home]\nendpoint="home.internal"\nserver_public_key="fixture"\n[policy]\ndatapath="packet"\n[[paths]]\nname="one"\n'
    release = (directory / "release.sha256").read_text().strip()
    paths = {
        "one": {
            "address_cidr": "192.0.2.10/32",
            "private_key": base64.b64encode(os.urandom(32)).decode(),
        }
    }
    policy = {
        "app-config": "\n".join(
            [
                "set zippie.boot release " + release,
                "set zippie.boot service enabled",
                "set zippie.boot paths " + base64.b64encode(json.dumps(paths).encode()).decode(),
                "set zippie.boot archive "
                + base64.b64encode((directory / "release.zip").read_bytes()).decode(),
                "set zippie.boot config " + base64.b64encode(config).decode(),
                "set zippie.datapath key.current " + base64.b64encode(os.urandom(32)).decode(),
            ]
        )
    }
    events = []

    def post(url, payload):
        if url.endswith("/challenge"):
            return {"nonce": str(len(events))}
        assert payload["signature_b64"] == "signed-" + payload["nonce"]
        if url.endswith("/config"):
            events.append("fetch")
            return {"files": policy, "revision": "r1"}
        assert url.endswith("/report")
        assert "key.current" not in json.dumps(payload)
        events.append(payload["steps"][0]["outcome"])
        return {"accepted": True}

    monkeypatch.setattr(musterwrt, "_post", post)
    monkeypatch.setattr(musterwrt, "sign_nonce", lambda n, p: "signed-" + n)
    return recover, root, policy, events


def test_boot_repairs_then_noop(boot):
    recover, root, _, events = boot

    def service(action):
        events.append(action)
        return action != "enabled" or "enable" in events

    def healthy(_):
        return "restart" in events

    recover.converge(root, service, healthy)
    assert events == ["fetch", "enabled", "enable", "restart", "ready"]
    for path in (
        "etc/init.d/zippie",
        "usr/bin/zippie",
        "opt/zippie-agent/zippie/agent.py",
        "etc/zippie/zippie.toml",
        "etc/zippie/bond.key",
        "etc/zippie/keys.json",
    ):
        assert (root / path).stat().st_size > 0
    assert (root / "etc/zippie/bond.key").stat().st_mode & 0o777 == 0o600
    events.clear()
    recover.converge(root, lambda action: events.append(action) or True, lambda _: True)
    assert events == ["fetch", "enabled", "ready"]


@pytest.mark.parametrize(
    "fault", ["unknown", "digest", "service", "missing", "invalid", "safe", "tampered"]
)
def test_refused_policy(boot, fault):
    recover, root, policy, events = boot
    body = policy["app-config"]
    if fault == "unknown":
        policy["app-config"] += "\nset zippie.boot command ignored"
    if fault == "digest":
        policy["app-config"] = body.replace("release ", "release wrong")
    if fault == "service":
        policy["app-config"] = body.replace("enabled", "disabled")
    if fault == "missing":
        policy.clear()
    if fault == "invalid":
        policy["app-config"] = body.replace("config ", "config !")
    if fault == "safe":
        (root / "etc/zippie/safe-mode").touch()
    if fault == "tampered":
        (root / "etc/zippie-boot/release.sha256").write_bytes(b"damaged")
    with pytest.raises((recover.muster.Refused, ValueError, KeyError)):
        recover.converge(root, events.append, lambda _: True)
    assert not (root / "etc/init.d/zippie").exists()
    assert not (root / "etc/zippie/bond.key").exists()
    assert events in ([], ["fetch"], ["fetch", "refused"])


def test_retry_after_failed_start(boot):
    recover, root, _, events = boot
    with pytest.raises(recover.muster.Unreachable):
        recover.converge(root, lambda op: events.append(op) or True, lambda _: False)
    assert events[-1] == "unhealthy"
    events.clear()
    recover.converge(root, lambda op: events.append(op) or True, lambda _: "restart" in events)
    assert events == ["fetch", "enabled", "restart", "ready"]


def test_prepare_preserves_existing_entries_without_contact(tmp_path):
    import sys

    root = tmp_path / "stage"
    (root / "etc").mkdir(parents=True)
    saved = root / "etc/sysupgrade.conf"
    saved.write_text("/etc/existing\n")
    for _ in range(2):
        subprocess.run(
            [sys.executable, str(SOURCE / "release.py"), str(root), "--prepare"], check=True
        )
    assert saved.read_text().splitlines().count("/etc/existing") == 1
    for path in (
        "/etc/zippie/muster/",
        "/etc/zippie-boot/",
        "/etc/init.d/zippie-recover",
        "/opt/python/",
        "/etc/rc.d/S98zippie-recover",
        "/usr/bin/python3",
    ):
        assert saved.read_text().splitlines().count(path) == 1
    assert (root / "etc/rc.d/S98zippie-recover").resolve() == root / "etc/init.d/zippie-recover"
    assert (root / "etc/zippie-boot/musterwrt.py").is_file()
    assert (root / "etc/zippie-boot/release.zip").is_file()
    assert not (root / "etc/zippie").exists()


def test_malformed_config_cannot_replace_working_release(boot):
    import base64

    recover, root, policy, events = boot
    recover.converge(root, lambda _: True, lambda _: True)
    config = root / "etc/zippie/zippie.toml"
    before = config.read_bytes()
    policy["app-config"] = "\n".join(
        "set zippie.boot config "
        + base64.b64encode(before.replace(b"packet", b"unsupported")).decode()
        if line.startswith("set zippie.boot config ")
        else line
        for line in policy["app-config"].splitlines()
    )
    with pytest.raises(recover.muster.Refused):
        recover.converge(root, events.append, lambda _: True)
    assert config.read_bytes() == before


def test_interrupted_restart_retried_even_if_old_process_answers(boot):
    recover, root, _, events = boot

    def interrupt(action):
        if action == "restart":
            raise OSError
        return True

    with pytest.raises(OSError):
        recover.converge(root, interrupt, lambda _: True)
    events.clear()
    recover.converge(root, lambda op: events.append(op) or True, lambda _: True)
    assert events == ["fetch", "enabled", "restart", "ready"]


def test_start_checks_running_build(boot, monkeypatch):
    import json

    recover, root, _, events = boot

    class WrongBuild:
        status = 200

        def request(self, *args):
            pass

        def getresponse(self):
            return self

        def read(self, size):
            return json.dumps({"build": {"fingerprint": "old"}}).encode()

        def close(self):
            pass

    monkeypatch.setattr(recover.http.client, "HTTPConnection", lambda *a, **kw: WrongBuild())
    with pytest.raises(recover.muster.Unreachable):
        recover.converge(root, lambda action: True, recover.status)
    assert events[-1] == "unhealthy"


def test_policy_fragment_merges_on_server(tmp_path):
    import sys
    import base64

    config = tmp_path / "config"
    config.write_text("[home]\nendpoint='router.example.com'\n")
    policy = tmp_path / ("b" * 64 + ".app-config")
    policy.write_text("set existing setting keep\n")
    import hashlib

    archive = tmp_path / "release.zip"
    archive.write_bytes(b"payload")
    paths = tmp_path / "paths"
    paths.write_text("{}")
    pin = hashlib.sha256(archive.read_bytes()).hexdigest()
    for _ in range(2):
        subprocess.run(
            [
                sys.executable,
                str(SOURCE / "declare.py"),
                pin,
                str(config),
                str(policy),
                str(paths),
                str(archive),
            ],
            check=True,
        )
    assert policy.read_text().splitlines() == [
        "set existing setting keep",
        "set zippie.boot release " + pin,
        "set zippie.boot service enabled",
        "set zippie.boot config " + base64.b64encode(config.read_bytes()).decode(),
        "set zippie.boot paths e30=",
        "set zippie.boot archive cGF5bG9hZA==",
    ]
    assert policy.stat().st_mode & 0o777 == 0o600


def test_declaration_refuses_role_scope(tmp_path):
    import sys

    role = tmp_path / "role.app-config"
    role.touch()
    result = subprocess.run(
        [
            sys.executable,
            str(SOURCE / "declare.py"),
            "a" * 64,
            str(role),
            str(role),
            str(role),
            str(role),
        ],
        capture_output=True,
    )
    assert result.returncode != 0
    assert not role.read_bytes()


def test_restart_rejects_stale_process(boot, monkeypatch):
    recover, root, _, _ = boot
    monkeypatch.setattr(recover, "agent_pids", lambda: {31}, raising=False)
    monkeypatch.setattr(recover.time, "sleep", lambda _: None)
    monkeypatch.setattr(recover, "status", lambda: True)
    monkeypatch.setattr(
        recover.subprocess, "run", lambda *a, **kw: subprocess.CompletedProcess([], 0)
    )
    with pytest.raises(recover.muster.Unreachable):
        recover.init("restart")


def test_template_is_refused(boot):
    import base64

    recover, root, policy, events = boot
    template = (SOURCE.parents[1] / "travel/gl-mt3000/zippie.toml").read_bytes()
    policy["app-config"] = "\n".join(
        "set zippie.boot config " + base64.b64encode(template).decode()
        if line.startswith("set zippie.boot config ")
        else line
        for line in policy["app-config"].splitlines()
    )
    with pytest.raises(recover.muster.Refused):
        recover.converge(root, events.append, lambda _: True)
    assert not (root / "etc/init.d/zippie").exists()


def test_failed_change_rolls_back(boot):
    import base64

    recover, root, policy, events = boot
    recover.converge(root, lambda _: True, lambda _: True)
    config = root / "etc/zippie/zippie.toml"
    before = config.read_bytes()
    replacement = before + b"\n# update\n"
    policy["app-config"] = policy["app-config"].replace(
        base64.b64encode(before).decode(), base64.b64encode(replacement).decode()
    )
    events.clear()
    with pytest.raises(recover.muster.Unreachable):
        recover.converge(
            root, lambda op: events.append(op) or True, lambda _: config.read_bytes() == before
        )
    assert config.read_bytes() == before
    assert events.count("restart") == 2


def test_wiped_client_and_missing_release(boot):
    from zippie.config import load_config

    recover, root, policy, events = boot
    (root / "etc/zippie-boot/release.zip").unlink()
    recover.converge(root, lambda _: True, lambda _: True)
    config = load_config(root / "etc/zippie/zippie.toml")
    assert bool(config.paths[0].private_key)
    assert config.paths[0].address_cidr == "192.0.2.10/32"
    assert events[-1] == "ready"
