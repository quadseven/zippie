"""The console: listeners, TLS, write authorization, and the request routes.

Moved out of BondAgent.start_dashboard (#374), where the handler was a class
defined inside the method and closed over the whole agent. Nothing here reaches
the agent except through ConsoleSeam, so the handler can be stood up against a
fake in a test without building a BondAgent.

READS ARE OPEN AND WRITES ARE NOT. The status page is what people look at, and
gating it would mean pasting a token into a phone before you could see whether
your internet works. Announce, withdraw, pairing approval and leg edits change
what the router dials, so they require a trusted device or the legacy bearer token.
"""

from __future__ import annotations

import gzip
import hashlib
import json
import logging
import math
import re
import secrets
import ssl
import threading
import time
from contextlib import ExitStack
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Protocol
from urllib.parse import parse_qs, unquote, urlparse

from zippie.bearer_rollback import DEFAULT_TTL_S, MAX_TTL_S, BearerRollback
from zippie.config import validate_dashboard_tls
from zippie.dynamic import (
    RELAY_FILE,
    DynamicLegs,
    RoamingRefused,
    announce_host,
    relay_bindings,
    withdraw_reason,
)
from zippie.models import AgentConfig
from zippie.pairing import PairingRequests

# THE AGENT'S LOGGER, not a new one. Operators read these lines from logread
# as zippie.agent (dashboard on, leg announced, console refused) and run that
# logger at INFO; a new name would change both what they see and what level
# it is kept at, which the move must not do.
log = logging.getLogger("zippie.agent")

# Below this, compressing spends CPU to save nothing worth having. This runs on
# a router whose packets-per-second budget is already the scarce resource
# (#22), so the cheap thing is to not bother on small bodies.
GZIP_MIN_BYTES = 1024

# Fastest deflate level: JSON status/series payloads compress nearly as well at
# level 1 as at the default level 9 while using a fraction of the router CPU.
GZIP_COMPRESS_LEVEL = 1

# Largest request body any route reads. An unbounded read lets anything on the
# LAN sit on a socket and grow the router's memory until it dies.
MAX_BODY_BYTES = 16384


class ConsoleSeam(Protocol):
    """Everything the console needs from the agent, and nothing else.

    BondAgent satisfies it as it stands. A test satisfies it with a small fake.
    """

    dynamic: DynamicLegs
    pairing: PairingRequests
    bearer_rollback: BearerRollback

    def console_token(self) -> str: ...

    def status_dict(self) -> dict[str, Any]: ...

    def set_leg_fields(self, name: str, fields: dict[str, Any]) -> dict[str, Any]: ...

    def series_payload(self, since: int | None) -> dict[str, Any]: ...

    def discovery_roster(self) -> list[dict[str, Any]]: ...

    def issue_device_key(self, name: str) -> dict[str, Any] | None: ...
    def bootstrap_probe_active(self) -> bool: ...


def encode_body(raw: bytes, accept_encoding: str | None) -> tuple[bytes, str | None]:
    """Gzip `raw` when the client accepts it and the body is large enough.

    Returns (body, content_encoding) where content_encoding is None for plain
    bytes - the caller only sets the header when there is one, because a
    `Content-Encoding: identity` header is legal but pointless.
    """
    if not accept_encoding or "gzip" not in accept_encoding.lower():
        return raw, None
    if len(raw) < GZIP_MIN_BYTES:
        return raw, None
    # mtime=0: without it gzip stamps the current time into the header, so two
    # identical payloads produce different bytes and nothing downstream can
    # cache or compare them.
    return gzip.compress(raw, compresslevel=GZIP_COMPRESS_LEVEL, mtime=0), "gzip"


def encode_json_body(payload: Any, accept_encoding: str | None):
    """Serialise `payload`, gzipping it when the client said it could.

    Lives at module scope, and not inside the request handler, so it can be
    tested without standing up an HTTP server.

    Returns (body, content_encoding) where content_encoding is None for plain
    JSON - the caller only sets the header when there is one, because a
    `Content-Encoding: identity` header is legal but pointless.

    Gzip is nearly all of the win for /api/series: the payload is repetitive
    JSON numbers, which is deflate's best case. Measured 534473 bytes and 28.46
    s over the tailnet before this, against 0.74 s for /api/status (#43).
    """
    raw = json.dumps(payload).encode("utf-8")
    return encode_body(raw, accept_encoding)


# How a write made with a phone's certificate is named; any other is an address.
DEVICE_ACTOR = "device:"


def _dashboard_tls_context(config: AgentConfig) -> ssl.SSLContext | None:
    if not validate_dashboard_tls(
        config.dashboard_tls_port,
        config.dashboard_tls_cert,
        config.dashboard_tls_key,
        client_ca=config.dashboard_client_ca,
        device_records=config.dashboard_device_records,
    ):
        return None

    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(config.dashboard_tls_cert, config.dashboard_tls_key)
    if config.dashboard_client_ca:
        context.load_verify_locations(cafile=config.dashboard_client_ca)
        context.verify_mode = ssl.CERT_OPTIONAL
    return context


def _device_id(records_path: str, certificate: bytes) -> str | None:
    """Look up the verified TLS leaf in the current home-provisioned snapshot."""
    try:
        snapshot = json.loads(Path(records_path).read_text(encoding="utf-8"))
    except (OSError, ValueError, RecursionError):
        log.warning("console could not read device authorization records")
        return None
    if not isinstance(snapshot, dict) or snapshot.get("version") != 1:
        return None
    devices = snapshot.get("devices")
    if not isinstance(devices, list):
        return None
    fingerprint = hashlib.sha256(certificate).hexdigest()
    records = [device for device in devices if isinstance(device, dict)]
    matches = [device for device in records if device.get("fingerprint_sha256") == fingerprint]
    if len(matches) != 1:
        return None
    record = matches[0]
    identity = record.get("device_id")
    if (
        record.get("status") != "active"
        or record.get("migration_status") not in ("migrated", "not_migrated")
        or not isinstance(identity, str)
        or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}", identity)
        or any(other is not record and other.get("device_id") == identity for other in records)
    ):
        return None
    return identity


def _migration_in_progress(records_path: str) -> bool:
    """Allow legacy writes only when a readable snapshot shows migration is pending."""
    try:
        snapshot = json.loads(Path(records_path).read_text(encoding="utf-8"))
    except (OSError, ValueError, RecursionError) as exc:
        log.warning("cannot read migration records at %s: %s", records_path, exc)
        return False
    devices = snapshot.get("devices") if isinstance(snapshot, dict) else None
    if (
        not isinstance(devices, list)
        or snapshot.get("version") != 1
        or any(
            not isinstance(device, dict)
            or device.get("migration_status") not in ("migrated", "not_migrated")
            for device in devices
        )
    ):
        log.warning("invalid migration records at %s", records_path)
        return False
    return not devices or any(device["migration_status"] == "not_migrated" for device in devices)


# A TLS handshake must not run in the accept loop. Wrapping the LISTENING
# socket looks equivalent and is not: ssl.SSLSocket.accept() completes the
# handshake before it returns, so one client that opens TCP and never sends a
# ClientHello holds serve_forever() and NOTHING else is ever accepted. No
# credentials, no TLS and no traffic are needed to do it, and dashboard_host is
# 0.0.0.0 - a port scanner or a captive-portal probe does it by accident.
#
# That matters here more than the usual availability argument: this console is
# how phones announce themselves as legs, and an announce that cannot reach it
# is indistinguishable from a phone that never tried (#255). A stalled listener
# would read as the outage of 2026-08-20 all over again.
#
# So the listening socket stays plain, and each accepted connection is wrapped
# unhandshaken and handed to the worker thread, which completes the handshake
# under a timeout. The handler class is shared with the HTTP listener and is
# deliberately left untouched.
_TLS_HANDSHAKE_TIMEOUT_S = 10.0

# How long one socket read or write in a request may wait. The console runs
# inside the bond agent, so a connection it keeps is a file descriptor and a
# thread taken from the process that opens leg sockets and runs ip, wg and tc.
# With no timeout, a client that opened TCP and sent nothing, or sent half a
# request, kept both for as long as it liked (#534).
_REQUEST_TIMEOUT_S = 10.0

# How many connections one listener holds at once. The timeout alone frees a
# connection only after it expires, so a client opening them faster than that
# could still use up every descriptor the agent has. A phone renews its leg
# every 15 s, so ordinary use needs a handful of these, not dozens.
_MAX_CONNECTIONS = 32


class _ConsoleHTTPServer(ThreadingHTTPServer):
    """A console listener that holds at most `max_connections` at once.

    A connection past the limit is closed as soon as it is accepted, before a
    thread is started for it. Refusing is the right answer under that load: a
    phone retries its announce on its next renewal, and the agent keeps its
    descriptors for the bond.
    """

    def __init__(
        self,
        address: tuple[str, int],
        handler: type[BaseHTTPRequestHandler],
        max_connections: int | None = None,
    ) -> None:
        limit = _MAX_CONNECTIONS if max_connections is None else max_connections
        self._slots = threading.BoundedSemaphore(limit)
        self._limit = limit
        self._refused = 0
        self._refusal_logged_at: float | None = None
        super().__init__(address, handler)

    def process_request(self, request: Any, client_address: Any) -> None:
        if not self._slots.acquire(blocking=False):
            self._note_refusal(client_address)
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except BaseException:
            self._slots.release()
            raise

    def process_request_thread(self, request: Any, client_address: Any) -> None:
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._slots.release()

    def _note_refusal(self, client_address: Any) -> None:
        # At most one warning a minute, carrying the count, not one per
        # refused connection: whatever fills the console would otherwise fill
        # the log as well. Called only from the accept loop's thread.
        self._refused += 1
        now = time.monotonic()
        if self._refusal_logged_at is not None and now - self._refusal_logged_at < 60:
            return
        self._refusal_logged_at = now
        log.warning(
            "console is holding %d connections, its limit; refused %d, the latest from %s",
            self._limit,
            self._refused,
            client_address[0],
        )
        self._refused = 0


class _TLSHTTPServer(_ConsoleHTTPServer):
    """HTTPS listener that handshakes per connection, off the accept loop."""

    def __init__(
        self,
        address: tuple[str, int],
        handler: type[BaseHTTPRequestHandler],
        tls_context: ssl.SSLContext,
        handshake_timeout: float = _TLS_HANDSHAKE_TIMEOUT_S,
        max_connections: int | None = None,
    ) -> None:
        self._tls_context = tls_context
        self._handshake_timeout = handshake_timeout
        super().__init__(address, handler, max_connections)

    def get_request(self) -> tuple[Any, Any]:
        # Plain accept: the socket is NOT wrapped, so this returns as soon as
        # the TCP connection exists. The timeout also bounds a client that
        # handshakes and then dribbles its request.
        conn, addr = self.socket.accept()
        conn.settimeout(self._handshake_timeout)
        return (
            self._tls_context.wrap_socket(conn, server_side=True, do_handshake_on_connect=False),
            addr,
        )

    def finish_request(self, request: Any, client_address: Any) -> None:
        # Runs in the per-connection thread that ThreadingMixIn just spawned,
        # which closes the request and frees its connection slot afterwards
        # whichever way this returns.
        try:
            request.do_handshake()
        except (OSError, ssl.SSLError) as exc:
            # A failed or abandoned handshake is a client problem, not a server
            # fault. Logged at debug because anything scanning the LAN produces
            # these and they must not drown the log the operator reads.
            log.debug("console TLS handshake from %s failed: %s", client_address, exc)
            return
        super().finish_request(request, client_address)


def _open_dashboard_listeners(
    config: AgentConfig,
    handler: type[BaseHTTPRequestHandler],
) -> tuple[ThreadingHTTPServer, ThreadingHTTPServer | None]:
    host = config.dashboard_host
    tls_context = _dashboard_tls_context(config)

    # Hold both sockets in an ExitStack until both are ready. If either bind or
    # TLS wrapping fails, neither half of the migration is left open.
    with ExitStack() as servers:
        http = servers.enter_context(_ConsoleHTTPServer((host, config.dashboard_port), handler))
        https = None
        if tls_context is not None:
            https = servers.enter_context(
                _TLSHTTPServer((host, config.dashboard_tls_port), handler, tls_context)
            )
        servers.pop_all()

    return http, https


def _serve_dashboard_listeners(
    host: str,
    http: ThreadingHTTPServer,
    https: ThreadingHTTPServer | None,
) -> None:
    started = []
    try:
        for scheme, server in (("http", http), ("https", https)):
            if server is None:
                continue
            thread = threading.Thread(
                target=server.serve_forever,
                name=f"zippie-{scheme}",
                daemon=True,
            )
            thread.start()
            started.append(server)
            log.info("dashboard on %s://%s:%s", scheme, host, server.server_address[1])
    except Exception:
        for server in reversed(started):
            server.shutdown()
        for server in (https, http):
            if server is not None:
                server.server_close()
        raise


def _announce_host_for(body: dict, source: str, warned: dict, name: str) -> str:
    """Which host to dial for this announce, warning once when it disagrees.

    THE PACKET BEATS THE CLAIM (#252) - dynamic.announce_host carries the full
    argument and the measurement behind it. The short version: a phone on two
    networks offers the wrong address, and the router can see which one the
    announce actually reached it from.

    Split out of do_POST rather than inlined because that handler was already
    at the complexity cap, and a request handler that grows a branch per field
    is how the interesting logic ends up somewhere untestable.
    """
    claimed = str(body.get("host") or "")
    host = announce_host(claimed, source)
    if claimed and claimed != host:
        # ONCE PER LEG, not once per renewal. A phone renews every 15s and a
        # line each time buries the one that matters.
        if warned.get(name) != claimed:
            warned[name] = claimed
            log.warning(
                "leg %r announced host %r but reached us from %s - dialing %s, "
                "the address that demonstrably works (#252). A phone on two "
                "networks offers the wrong one.",
                name or "<unnamed>",
                claimed,
                source,
                host,
            )
    elif claimed:
        warned.pop(name, None)
    return host


def _within_binding(binding: tuple[str, int], path: str, body: dict) -> bool:
    """A managed credential cannot edit priority or another phone's endpoint."""
    name, port = binding
    return (
        body.get("name") == name
        and (path == "/api/legs/withdraw" or body.get("port") == port)
        and "tier" not in body
        and "weight" not in body
    )


def _token_matches(authorization: str | None, token: str) -> bool:
    """Whether a request's Authorization header carries the write token.

    CONSTANT TIME, because a byte-at-a-time comparison on a token leaks it one
    byte per request to anything that can time the reply, and this endpoint is
    on a wifi network the attacker is already on.
    """
    offered = authorization or ""
    offered = offered[7:] if offered.startswith("Bearer ") else ""
    return secrets.compare_digest(offered, token)


_FALLBACK_HTML = """<!doctype html><html><body><h1>Zippie</h1>
<pre id=o>loading</pre>
<script>
async function t(){const j=await (await fetch('/api/status')).json();
o.textContent=JSON.stringify(j,null,2)} t(); setInterval(t,1000)
</script></body></html>"""

_DASHBOARD_CANDIDATES = (
    Path(__file__).resolve().parents[3] / "dashboard" / "static" / "index.html",
    Path("/opt/zippie/dashboard/static/index.html"),
    Path("/usr/share/zippie/index.html"),
)

_DASHBOARD_CACHE_LOCK = threading.Lock()
_DASHBOARD_CACHE: tuple[tuple[str, int, int], bytes, bytes | None, str] | None = None


def _etag_matches(header: str | None, etag: str) -> bool:
    """True when an If-None-Match header matches `etag`."""
    if not header:
        return False
    target = etag.strip()
    for part in header.split(","):
        tag = part.strip()
        if tag == "*":
            return True
        if tag.startswith("W/"):
            tag = tag[2:].strip()
        if tag == target:
            return True
    return False


def _dashboard_asset() -> tuple[bytes, bytes | None, str]:
    """Return `(raw_bytes, gzipped_bytes_or_none, etag)` for the dashboard HTML.

    Cached by `(path, st_mtime_ns, st_size)` so repeated page loads avoid
    re-reading and re-compressing index.html on the router.
    """
    global _DASHBOARD_CACHE
    chosen: Path | None = None
    key: tuple[str, int, int] = ("<fallback>", 0, len(_FALLBACK_HTML))
    for here in _DASHBOARD_CANDIDATES:
        try:
            st = here.stat()
        except OSError:
            continue
        if here.is_file():
            chosen = here
            key = (str(here), st.st_mtime_ns, st.st_size)
            break

    with _DASHBOARD_CACHE_LOCK:
        if _DASHBOARD_CACHE is not None and _DASHBOARD_CACHE[0] == key:
            return _DASHBOARD_CACHE[1], _DASHBOARD_CACHE[2], _DASHBOARD_CACHE[3]

    raw = chosen.read_bytes() if chosen is not None else _FALLBACK_HTML.encode("utf-8")
    etag = f'"{hashlib.sha256(raw).hexdigest()[:16]}"'
    gz, enc = encode_body(raw, "gzip")
    gz_bytes = gz if enc == "gzip" else None

    with _DASHBOARD_CACHE_LOCK:
        _DASHBOARD_CACHE = (key, raw, gz_bytes, etag)
    return raw, gz_bytes, etag


class ConsoleHandler(BaseHTTPRequestHandler):
    """The console's routes. make_handler binds a seam to a subclass of it."""

    seam: ConsoleSeam
    device_records: str
    # Which host each leg last CLAIMED, when that differed from where its
    # announce came from (#252). Only for de-duplicating the warning: a
    # phone renews every 15s and one line per renewal would bury it. Set per
    # make_handler call, never shared between two consoles.
    claimed_hosts: dict[str, str]

    def log_message(self, fmt: str, *args: Any) -> None:
        log.debug("http: " + fmt, *args)

    def _reject(self, code: int, message: str) -> None:
        # LOGGED AT WARNING, NOT DEBUG. The agent runs at INFO unless
        # somebody passes --verbose, so a refusal recorded at debug is
        # a refusal recorded nowhere. That cost a night: a phone on the
        # router's wifi held a stale console token, every announce it
        # made was answered 401 in silence, and from the router the
        # device was indistinguishable from one that never tried.
        #
        # The caller is named because "an announce was refused" does
        # not tell you WHICH device to go fix.
        #
        # NEVER the token, offered or real. A log that debugs an auth
        # failure by printing the credential is the worse bug, and this
        # file sits on a router whose filesystem is readable by
        # anything that gets a shell.
        log.warning(
            "console refused %s %s from %s: %d %r",
            self.command,
            self.path,
            self.client_address[0],
            code,
            message,
        )
        body = json.dumps({"error": message}).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    relay_file: Path | None = None

    def _managed_relay(self, path: str) -> tuple[str, int] | None:
        if (
            self.relay_file is None
            or not isinstance(self.connection, ssl.SSLSocket)
            or path not in ("/api/legs/announce", "/api/legs/withdraw")
        ):
            return None
        offered = self.headers.get("Authorization")
        if not offered or not offered.isascii():
            return None
        try:
            roster = relay_bindings(self.relay_file.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return None
        except (OSError, ValueError):
            log.warning("managed relay roster unavailable")
            return None
        for name, (port, token) in roster.items():
            if _token_matches(offered, token):
                return name, port
        return None

    def _write_actor(
        self,
        *,
        legacy_pairing: bool = False,
        managed_relay: bool = False,
        allow_migration_bearer: bool = False,
    ) -> str | None:
        if self.device_records and isinstance(self.connection, ssl.SSLSocket):
            certificate = self.connection.getpeercert(binary_form=True)
            if certificate:
                identity = _device_id(self.device_records, certificate)
                if identity is not None:
                    return f"{DEVICE_ACTOR}{identity}"
                self._reject(403, "client certificate is not authorized")
                return None
        if (
            legacy_pairing
            or managed_relay
            or _token_matches(self.headers.get("Authorization"), self.seam.console_token())
        ):
            # When certificate migration is complete, bearer tokens are refused
            # unless the rollback path is enabled. During the migration itself
            # (records unconfigured, empty, or any device not_migrated) bearer tokens
            # remain accepted so a device that has not yet migrated can still
            # reach the console. The rollback re-enables bearer acceptance after
            # completion, bounded by a TTL and reported on /api/status.
            if (
                self.device_records
                and not legacy_pairing
                and not allow_migration_bearer
                and not _migration_in_progress(self.device_records)
                and not self.seam.bearer_rollback.is_enabled()
            ):
                self._reject(
                    401,
                    "bearer tokens are refused outside migration or active rollback",
                )
                return None
            return self.client_address[0]
        self._reject(401, "bad or missing bearer token")
        return None

    def _json_body(self) -> dict | None:
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            return None
        if length <= 0 or length > MAX_BODY_BYTES:
            return None
        try:
            body = json.loads(self.rfile.read(length))
        except (ValueError, OSError):
            return None
        return body if isinstance(body, dict) else None

    def _bearer_rollback_control(self) -> None:
        """Enable or disable the bearer rollback (#344). Only this route."""
        # The rollback control itself is write-protected: an authenticated
        # operator (certificate or bearer token) enables or disables it.
        # The old bearer credential remains valid for this one local
        # recovery control after migration. Other writes stay gated until
        # rollback is enabled.
        actor = self._write_actor(allow_migration_bearer=True)
        if actor is None:
            return
        body = self._json_body()
        if body is None:
            self._reject(400, "body must be a JSON object, 1..16384 bytes")
            return
        enable = body.get("enable")
        if not isinstance(enable, bool):
            self._reject(400, "enable must be a JSON boolean")
            return
        ttl_error = f"ttl_s must be finite and between 0 and {MAX_TTL_S} seconds"
        ttl_value = body.get("ttl_s", DEFAULT_TTL_S)
        if isinstance(ttl_value, bool) or not isinstance(ttl_value, (int, float)):
            self._reject(400, ttl_error)
            return
        try:
            ttl_s = float(ttl_value)
        except (TypeError, ValueError, OverflowError):
            self._reject(400, ttl_error)
            return
        if not math.isfinite(ttl_s) or not 0 < ttl_s <= MAX_TTL_S:
            self._reject(400, ttl_error)
            return
        if enable:
            self.seam.bearer_rollback.enable(ttl_s=ttl_s)
        else:
            self.seam.bearer_rollback.disable()
        self._invalidate_status_cache()
        self._ok_json({"enabled": self.seam.bearer_rollback.is_enabled()})

    def do_POST(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        if parsed.path == "/api/legs/pair":
            actor = self._write_actor(legacy_pairing=True)
            if actor is not None:
                self._pair_ask(actor)
            return
        if parsed.path == "/api/console/bearer-rollback":
            self._bearer_rollback_control()
            return
        if parsed.path not in (
            "/api/legs/announce",
            "/api/legs/withdraw",
            "/api/legs/pair/approve",
        ):
            self._reject(404, "not found")
            return
        # AUTHENTICATED, because an announcement adds a leg the router
        # will DIAL. Unauthenticated, anything on this wifi could point
        # the bond at an address it chose.
        binding = self._managed_relay(parsed.path)
        actor = self._write_actor(managed_relay=binding is not None)
        if actor is None:
            return
        body = self._json_body()
        if body is None:
            self._reject(400, "body must be a JSON object, 1..16384 bytes")
            return

        if binding and not _within_binding(binding, parsed.path, body):
            self._reject(403, "request outside the managed relay binding")
            return

        if parsed.path == "/api/legs/pair/approve":
            self._pair_approve(body, actor)
            return

        if parsed.path.endswith("withdraw"):
            name = str(body.get("name") or "")
            # The reason is optional; it is logged, echoed and published (zippie#522, #651).
            reason = withdraw_reason(body.get("reason"))
            # A held phone says why on every pass (#686). It explains a phone
            # that is not a leg; it never makes or keeps one.
            before = self.seam.dynamic.withdrawn_reports().get(name) or {}
            gone = self.seam.dynamic.withdraw(
                name, reason=reason, leg_report=body.get("leg_report")
            )
            held = self.seam.dynamic.withdrawn_reports().get(name) or {}
            self._invalidate_status_cache()
            # Every 15 s for as long as it is held, so only a change is news.
            repeat = (
                not gone
                and held.get("state") is not None
                and (held.get("state"), held.get("reason"))
                == (before.get("state"), before.get("reason"))
            )
            log.log(
                logging.DEBUG if repeat else logging.INFO,
                "leg withdrawn name=%r existed=%s reason=%s report=%s/%s by=%s",
                name or "<unnamed>",
                gone,
                reason or "none",
                held.get("state") or "none",
                held.get("reason") or "none",
                actor,
            )
            answer: dict[str, Any] = {"leg": name, "withdrawn": gone}
            if reason is not None:
                answer["reason"] = reason
            payload = json.dumps(answer).encode()
            self._ok(payload)
            return

        self._announce(body, actor, managed=binding is not None)

    def _announce(self, body: dict, actor: str, *, managed: bool = False) -> None:
        name = str(body.get("name") or "")
        host = _announce_host_for(body, self.client_address[0], self.claimed_hosts, name)

        try:
            leg = self.seam.dynamic.announce(
                name=name,
                host=host,
                port=int(body.get("port") or 0),
                label=str(body.get("label") or ""),
                weight=int(body.get("weight", 60)),
                # ABSENT means "join whatever is carrying", resolved
                # in reconcile_dynamic_legs. Defaulting to 1 here made
                # a silent announce evict every demoted leg (#67).
                tier=(None if body.get("tier") is None else int(body["tier"])),
                isp_name=body.get("isp_name"),
                relay_stats=body.get("relay_stats"),
                leg_report=body.get("leg_report"),
                managed=managed,
                # From the verified certificate, never from the body.
                device_id=(
                    actor.removeprefix(DEVICE_ACTOR) if actor.startswith(DEVICE_ACTOR) else None
                ),
                roaming=body.get("roaming"),
                roaming_allowed=body.get("roaming_allowed"),
                lease_s=float(body.get("lease_s", 45)),
            )
        except RoamingRefused as exc:
            self._invalidate_status_cache()
            log.info("leg refused name=%s reason=roaming by=%s", name.rstrip("\n"), actor)
            self._reject(409, str(exc))
            return
        except (ValueError, TypeError, OverflowError) as exc:
            # OverflowError is int() of the inf that json makes of
            # `1e999`: a bad request, answered as one, not a traceback
            # in the handler thread.
            self._reject(400, str(exc))
            return
        # The accepted side of the same story. Without it a leg appears
        # in the bond with no record of who asked for it, and a phone
        # that announces then goes quiet cannot be told apart from one
        # that never announced at all.
        self._invalidate_status_cache()
        log.info(
            "leg announced name=%s endpoint=%s by=%s",
            leg.name.rstrip("\n"),
            leg.relay_endpoint,
            actor,
        )
        self._ok(
            json.dumps(
                {
                    "leg": leg.name,
                    "endpoint": leg.relay_endpoint,
                    "lease_s": round(self.seam.dynamic.remaining(leg.name) or 0, 1),
                }
            ).encode()
        )

    def _pair_ask(self, actor: str) -> None:
        """The phone's half of the handshake, asked until approved.

        Legacy clients may ask before they have a credential. The pairing
        flow binds the request and token collection to the source address.
        """
        body = self._json_body()
        if body is None:
            self._reject(400, "body must be a JSON object, 1..16384 bytes")
            return
        host = self.client_address[0]
        collected = self.seam.pairing.collect(host, str(body.get("code") or ""))
        if collected is not None:
            log.info("pairing complete name=%r by=%s", collected.name, actor)
            reply: dict[str, Any] = {"pairing": "approved", "token": self.seam.console_token()}
            # The phone's own discovery credential (#470). It holds a secret,
            # so like the token it goes back once, to the address that asked.
            device = self.seam.issue_device_key(collected.name)
            if device is not None:
                reply["device"] = device
            self._invalidate_status_cache()
            self._ok(json.dumps(reply).encode())
            return
        known = any(r["host"] == host for r in self.seam.pairing.pending())
        try:
            req = self.seam.pairing.request(
                name=str(body.get("name") or ""),
                label=str(body.get("label") or ""),
                host=host,
                link=str(body.get("link") or ""),
            )
        except ValueError as exc:
            self._reject(400, str(exc))
            return
        self._invalidate_status_cache()
        # Once per request, not once per poll. Never the code.
        if not known:
            log.info("pairing requested name=%r link=ethernet by=%s", req.name, actor)
        reply = {
            "pairing": "pending",
            "code": req.code,
            "expires_s": round(self.seam.pairing.ttl_s, 1),
        }
        self._ok(json.dumps(reply).encode())

    def _pair_approve(self, body: dict, actor: str) -> None:
        """The operator's half: the code read off the phone's screen."""
        req = self.seam.pairing.approve(str(body.get("code") or ""))
        if req is None:
            self._reject(403, "no pending pairing with that code")
            return
        self._invalidate_status_cache()
        log.info(
            "pairing approved name=%r host=%s by=%s",
            req.name,
            req.host,
            actor,
        )
        self._ok(json.dumps({"leg": req.name, "approved": True}).encode())

    def _ok(
        self,
        body: bytes,
        content_type: str = "application/json",
        *,
        encoding: str | None = None,
        etag: str | None = None,
        vary: bool = False,
    ) -> None:
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        if encoding:
            self.send_header("Content-Encoding", encoding)
        if encoding or vary:
            # Content-Encoding varies by request header, so a cache
            # that stores one and serves it to the other hands a
            # gzip stream to a client that asked for plain JSON.
            self.send_header("Vary", "Accept-Encoding")
        if etag:
            self.send_header("ETag", etag)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _ok_json(self, payload: Any) -> None:
        body, encoding = encode_json_body(payload, self.headers.get("Accept-Encoding"))
        self._ok(body, "application/json", encoding=encoding)

    def _invalidate_status_cache(self) -> None:
        invalidate = getattr(self.seam, "invalidate_status_cache", None)
        if callable(invalidate):
            invalidate()

    def _serve_status(self) -> None:
        status_response = getattr(self.seam, "status_response", None)
        if callable(status_response):
            body, encoding = status_response(self.headers.get("Accept-Encoding"))
            self._ok(body, "application/json", encoding=encoding, vary=True)
            return
        self._ok_json(self.seam.status_dict())

    def _serve_dashboard(self) -> None:
        raw, gz_bytes, etag = _dashboard_asset()
        if _etag_matches(self.headers.get("If-None-Match"), etag):
            self.send_response(304)
            self.send_header("ETag", etag)
            self.send_header("Vary", "Accept-Encoding")
            self.end_headers()
            return
        accept = self.headers.get("Accept-Encoding") or ""
        if gz_bytes is not None and "gzip" in accept.lower():
            self._ok(
                gz_bytes,
                "text/html; charset=utf-8",
                encoding="gzip",
                etag=etag,
                vary=True,
            )
            return
        self._ok(raw, "text/html; charset=utf-8", etag=etag, vary=True)

    def do_PUT(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        prefix = "/api/legs/"
        if not parsed.path.startswith(prefix):
            self._reject(404, "not found")
            return

        actor = self._write_actor()
        if actor is None:
            return

        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            self._reject(400, "bad Content-Length")
            return
        if length <= 0 or length > MAX_BODY_BYTES:
            self._reject(400, "body must be 1..16384 bytes")
            return
        try:
            fields = json.loads(self.rfile.read(length))
        except (ValueError, OSError):
            self._reject(400, "body is not JSON")
            return
        if not isinstance(fields, dict):
            self._reject(400, "body must be a JSON object")
            return

        name = unquote(parsed.path[len(prefix) :])
        try:
            entry = self.seam.set_leg_fields(name, fields)
        except KeyError:
            # Named so a typo is obvious rather than silently creating
            # overrides for a leg that does not exist.
            self._reject(404, f"no such leg: {name}")
            return
        except ValueError as exc:
            self._reject(400, str(exc))
            return

        self._invalidate_status_cache()
        log.info("leg fields updated name=%r by=%s", name, actor)
        self._ok(json.dumps({"leg": name, "applied": entry}).encode("utf-8"))

    def _serve_bootstrap_probe(self) -> None:
        """Answer Android's HTTP connectivity check while no leg carries (#18)."""
        active = bool(getattr(self.seam, "bootstrap_probe_active", lambda: False)())
        if not active:
            self.send_error(404)
            return
        self.send_response(204)
        self.send_header("Content-Length", "0")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()

    def do_HEAD(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        if parsed.path in {"/generate_204", "/gen_204"}:
            self._serve_bootstrap_probe()
            return
        self.send_error(404)

    def do_GET(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        if parsed.path in {"/generate_204", "/gen_204"}:
            self._serve_bootstrap_probe()
            return
        if parsed.path in {"/", "/index.html"}:
            self._serve_dashboard()
            return
        if parsed.path == "/api/status":
            self._serve_status()
            return
        if parsed.path == "/api/series":
            self._series(parsed.query)
            return
        if parsed.path == "/api/discovery/roster":
            # The roster carries peer-proof keys, so it needs write authority:
            # a paired device certificate or the console bearer token.
            if self._write_actor() is None:
                return
            self._ok_json(self.seam.discovery_roster())
            return
        if parsed.path.lower().endswith(".apk"):
            self.send_error(403, "serving APKs from agent dashboard is forbidden")
            return
        self.send_error(404)

    def _series(self, query: str) -> None:
        # Server-side history so the graph is populated on load and
        # survives a reload. `since` (epoch ms) lets the console poll
        # incrementally instead of refetching the hour.
        since = None
        raw = (parse_qs(query or "").get("since") or [None])[0]
        if raw is not None:
            try:
                since = int(raw)
            except ValueError:
                # Junk query param must not 500 the console.
                since = None
        self._ok_json(self.seam.series_payload(since))


def make_handler(
    seam: ConsoleSeam, *, device_records: str = "", state_dir: str = ""
) -> type[BaseHTTPRequestHandler]:
    """A request handler class bound to `seam`, shared by every listener."""
    return type(
        "Handler",
        (ConsoleHandler,),
        {
            "seam": seam,
            "claimed_hosts": {},
            "device_records": device_records,
            "relay_file": Path(state_dir) / RELAY_FILE if state_dir else None,
            # StreamRequestHandler applies this to the connection's socket, so
            # every read and write of a request is bounded (#534).
            "timeout": _REQUEST_TIMEOUT_S,
        },
    )
