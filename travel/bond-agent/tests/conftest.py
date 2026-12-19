from __future__ import annotations

import errno
import shutil
import socket
import socketserver
import subprocess
import urllib.error
from pathlib import Path

import pytest

from zippie import net as _net


def _loopback_works():
    """Whether this process may connect to a port on 127.0.0.1. A Loom lane
    runs this suite inside a sandbox that refuses loopback connections; CI and
    a developer's machine allow them, so there the hook below does nothing."""
    try:
        with socket.socket() as server:
            server.bind(("127.0.0.1", 0))
            server.listen(1)
            with socket.create_connection(server.getsockname(), timeout=5):
                return True
    except OSError:
        return False


LOOPBACK = _loopback_works()


def _refused_by_sandbox(exc):
    """True when exc, or what it wraps, is the sandbox's EPERM on a socket."""
    seen = set()
    while exc is not None and id(exc) not in seen:
        seen.add(id(exc))
        if isinstance(exc, PermissionError) and exc.errno == errno.EPERM:
            return True
        if isinstance(exc, urllib.error.URLError) and isinstance(exc.reason, BaseException):
            exc = exc.reason
            continue
        exc = exc.__cause__ or exc.__context__
    return False


# Tests whose loopback traffic runs in other threads, so a refused
# connection shows up as a missing answer rather than as EPERM.
NEEDS_LOOPBACK = (
    "test_transport_loopback.py::test_two_legs_sharing_one_home_port_each_get_their_own_answer",
    # travel runs in a thread and home answers over loopback UDP, so the
    # sandbox's refusal reads as "the first home never answered" (#414).
    "test_home_transport.py::test_travel_hears_a_restarted_home_on_keepalives_alone",
)


def pytest_collection_modifyitems(config, items):
    if LOOPBACK:
        return
    skip = pytest.mark.skip(reason="loopback refused by the lane check sandbox")
    for item in items:
        if item.nodeid.endswith(NEEDS_LOOPBACK):
            item.add_marker(skip)


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_makereport(item, call):
    """Inside the lane sandbox only, a test that fails because loopback was
    refused is reported as skipped, not failed (the same rule as Loom's
    tests/sandbox_caps.py). Outside it LOOPBACK is True and nothing changes."""
    outcome = yield
    report = outcome.get_result()
    if LOOPBACK or call.excinfo is None or report.passed:
        return
    if _refused_by_sandbox(call.excinfo.value):
        report.outcome = "skipped"
        report.longrepr = (
            str(item.fspath),
            item.location[1] or 0,
            "Skipped: loopback refused by the lane check sandbox",
        )


@pytest.fixture(autouse=True)
def _reset_firewall_memo():
    """ensure_firewall memoizes its applied iface set at module level; a memo
    leaked from one test makes any later iptables-activity assertion
    order-dependent."""
    _net._fw_applied = None
    yield
    _net._fw_applied = None


@pytest.fixture(scope="session", autouse=True)
def _fast_http_server_shutdown():
    """Lower BaseServer.serve_forever's default poll_interval during tests.

    Python's socketserver.BaseServer.serve_forever polls for shutdown every
    0.5s by default, stalling local HTTP server teardowns across the suite.
    Patching only in pytest keeps production idle polling on the router at
    0.5s while speeding up test teardowns.
    """
    original = socketserver.BaseServer.serve_forever

    def _serve_forever(self: socketserver.BaseServer, poll_interval: float = 0.01) -> None:
        return original(self, poll_interval=poll_interval)

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(socketserver.BaseServer, "serve_forever", _serve_forever)
        yield


def _unreadable_default_routes(args, **kwargs):
    return subprocess.CompletedProcess(args, 1, stdout="", stderr="")


@pytest.fixture
def mock_unreadable_default_routes(monkeypatch):
    """Patch net.run to return exit code 1 so _read_default_routes() never spawns `ip`."""
    monkeypatch.setattr(_net, "run", _unreadable_default_routes)


def _run_openssl(*args: str | Path) -> None:
    subprocess.run(
        ["openssl", *(str(arg) for arg in args)],
        check=True,
        capture_output=True,
    )


def _copy_with_mode(src: Path, dst: Path, mode: int) -> Path:
    dst.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(src, dst)
    dst.chmod(mode)
    return dst


class OpenSSLP256Factory:
    """Session-scoped read-only cache of real OpenSSL P-256 keys, CAs, and certs.

    Every key, CA, and certificate is generated once per pytest session via real
    `openssl` into read-only template files and copied into each caller's own
    `tmp_path` with 0600 key permissions so tests stay isolated in any order.
    """

    def __init__(self, cache_dir: Path) -> None:
        self._cache_dir = cache_dir
        self._keys: dict[str, Path] = {}
        self._self_signed: dict[tuple[str, int, str, str], Path] = {}
        self._cas: dict[tuple[str, str], tuple[Path, Path, Path]] = {}
        self._clients: dict[tuple[str, str, str], tuple[Path, Path]] = {}

    def _cached_key(self, name: str) -> Path:
        cached = self._keys.get(name)
        if cached is None:
            cached = self._cache_dir / "keys" / f"{name}.key"
            cached.parent.mkdir(parents=True, exist_ok=True)
            _run_openssl("ecparam", "-name", "prime256v1", "-genkey", "-noout", "-out", cached)
            cached.chmod(0o400)
            self._keys[name] = cached
        return cached

    def copy_key(self, dest: Path, name: str = "device") -> Path:
        """Copy a cached P-256 private key to `dest` with 0600 permissions."""
        return _copy_with_mode(self._cached_key(name), dest, 0o600)

    def _cached_self_signed(
        self,
        key_name: str,
        days: int,
        subject: str,
        variant: str,
    ) -> Path:
        cache_key = (key_name, days, subject, variant)
        cached = self._self_signed.get(cache_key)
        if cached is None:
            key = self._cached_key(key_name)
            filename = f"{key_name}-{days}-{variant}-{len(self._self_signed)}.crt"
            cached = self._cache_dir / "self-signed" / filename
            cached.parent.mkdir(parents=True, exist_ok=True)
            _run_openssl(
                "req",
                "-new",
                "-x509",
                "-key",
                key,
                "-subj",
                subject,
                "-days",
                str(days),
                "-out",
                cached,
            )
            cached.chmod(0o444)
            self._self_signed[cache_key] = cached
        return cached

    def self_signed_pem(
        self,
        key_name: str = "device",
        *,
        days: int = 90,
        subject: str = "/CN=travel-router",
        variant: str = "initial",
    ) -> str:
        """Return PEM text for a cached self-signed P-256 certificate."""
        return self._cached_self_signed(key_name, days, subject, variant).read_text(
            encoding="ascii"
        )

    def copy_self_signed_pair(
        self,
        dest_dir: Path,
        *,
        key_name: str = "device",
        filename_stem: str = "device",
        days: int = 90,
        subject: str = "/CN=travel-router",
        variant: str = "initial",
    ) -> tuple[Path, Path]:
        """Copy a cached P-256 key (0600) and self-signed cert (0644) into `dest_dir`."""
        key = self.copy_key(dest_dir / f"{filename_stem}.key", name=key_name)
        cert = _copy_with_mode(
            self._cached_self_signed(key_name, days, subject, variant),
            dest_dir / f"{filename_stem}.crt",
            0o644,
        )
        return key, cert

    def _cached_ca(
        self,
        name: str,
        subject: str = "/CN=Test phone CA",
    ) -> tuple[Path, Path, Path]:
        cache_key = (name, subject)
        cached = self._cas.get(cache_key)
        if cached is None:
            ca_dir = self._cache_dir / "cas" / f"{name}-{len(self._cas)}"
            ca_dir.mkdir(parents=True, exist_ok=True)
            ca_key = ca_dir / "ca.key"
            ca_crt = ca_dir / "ca.crt"
            client_cnf = ca_dir / "client.cnf"
            _run_openssl(
                "req",
                "-x509",
                "-newkey",
                "ec",
                "-pkeyopt",
                "ec_paramgen_curve:prime256v1",
                "-nodes",
                "-keyout",
                ca_key,
                "-out",
                ca_crt,
                "-days",
                "1",
                "-subj",
                subject,
                "-addext",
                "basicConstraints=critical,CA:TRUE",
            )
            client_cnf.write_text("extendedKeyUsage=clientAuth\n", encoding="ascii")
            ca_key.chmod(0o400)
            ca_crt.chmod(0o444)
            client_cnf.chmod(0o444)
            cached = (ca_crt, ca_key, client_cnf)
            self._cas[cache_key] = cached
        return cached

    def copy_ca(
        self,
        dest_dir: Path,
        name: str = "home",
        *,
        subject: str = "/CN=Test phone CA",
    ) -> Path:
        """Copy a cached P-256 CA cert and key (0600) into `dest_dir`; return cert path."""
        ca_crt, ca_key, _client_cnf = self._cached_ca(name, subject)
        _copy_with_mode(ca_key, dest_dir / "ca.key", 0o600)
        return _copy_with_mode(ca_crt, dest_dir / "ca.crt", 0o644)

    def _cached_client(
        self,
        ca_name: str,
        client_name: str,
        ca_subject: str = "/CN=Test phone CA",
    ) -> tuple[Path, Path]:
        cache_key = (ca_name, client_name, ca_subject)
        cached = self._clients.get(cache_key)
        if cached is None:
            ca_crt, ca_key, client_cnf = self._cached_ca(ca_name, ca_subject)
            client_dir = self._cache_dir / "clients" / f"{ca_name}-{len(self._clients)}"
            client_dir.mkdir(parents=True, exist_ok=True)
            key = client_dir / f"{client_name}.key"
            csr = client_dir / f"{client_name}.csr"
            cert = client_dir / f"{client_name}.crt"
            _run_openssl(
                "req",
                "-new",
                "-newkey",
                "ec",
                "-pkeyopt",
                "ec_paramgen_curve:prime256v1",
                "-nodes",
                "-keyout",
                key,
                "-out",
                csr,
                "-subj",
                f"/CN={client_name}",
            )
            _run_openssl(
                "x509",
                "-req",
                "-in",
                csr,
                "-CA",
                ca_crt,
                "-CAkey",
                ca_key,
                "-CAcreateserial",
                "-out",
                cert,
                "-days",
                "1",
                "-extfile",
                client_cnf,
            )
            key.chmod(0o400)
            cert.chmod(0o444)
            cached = (cert, key)
            self._clients[cache_key] = cached
        return cached

    def copy_client(
        self,
        dest_dir: Path,
        client_name: str,
        *,
        ca_name: str = "home",
        ca_subject: str = "/CN=Test phone CA",
    ) -> tuple[Path, Path]:
        """Copy a cached CA-signed P-256 client cert and key (0600) into `dest_dir`."""
        cached_crt, cached_key = self._cached_client(ca_name, client_name, ca_subject)
        cert = _copy_with_mode(cached_crt, dest_dir / f"{client_name}.crt", 0o644)
        key = _copy_with_mode(cached_key, dest_dir / f"{client_name}.key", 0o600)
        return cert, key


@pytest.fixture(scope="session")
def openssl_p256_factory(tmp_path_factory: pytest.TempPathFactory) -> OpenSSLP256Factory:
    """Session-scoped factory of cached P-256 keys, CAs, and certificates."""
    return OpenSSLP256Factory(tmp_path_factory.mktemp("openssl-p256-cache"))
