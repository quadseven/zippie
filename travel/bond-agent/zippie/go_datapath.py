"""The Go adapter behind DatapathPort: `zippie-datapath` as a child process (#733).

The agent keeps every decision and the Go process moves the packets. This module
is the two things between them: a client for the engine's control socket
(travel/datapath-go/zippie/control.go), and a supervisor that keeps one engine
alive and gives the bond back to Python when it cannot.

THE DESIRED LINK SET LIVES HERE. The engine is sent the whole set each time, so
an engine that restarts is told everything again by the next call, and nobody
has to know what it had before.

THE ENGINE NEVER OUTLIVES THE AGENT. It holds the read end of a pipe whose write
end only this process has, and stops when that closes, so even an agent that is
killed leaves no second engine holding the port.
"""

from __future__ import annotations

import collections
import ipaddress
import json
import logging
import os
import socket
import subprocess
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable

from zippie.classify import ClassifierConfig
from zippie.transport import LinkEndpoint

log = logging.getLogger("zippie.go_datapath")

# Shipped inside the package, so a deploy that rolls the package back rolls the
# engine back with it.
DEFAULT_BINARY = Path(__file__).resolve().parent / "bin" / "zippie-datapath"

_MIB = 1024 * 1024
# What the agent reads of every leg without a default.
_LEG_FIELDS = {"linked", "tx_bytes", "rx_bytes"}


@dataclass(frozen=True)
class GoEngine:
    """How to run the engine, and when to give up on it."""

    socket_path: Path
    binary: Path = DEFAULT_BINARY
    auth_key_file: str = ""
    # The router has about 150 MB free. The engine is asked to stay under the
    # first figure and is stopped at the second, before the kernel has to choose
    # which process to kill.
    memory_limit_mib: int = 32
    # See PolicyConfig.takeover_after_ms.
    takeover_after_ms: int = 0
    max_rss_mib: int = 64
    poll_s: float = 1.0
    call_timeout_s: float = 1.0
    start_timeout_s: float = 5.0
    # Polls in a row without an answer before the engine is taken for hung.
    max_missed_polls: int = 3
    restart_delay_s: float = 1.0
    # This many failures inside the window and Python takes over.
    max_failures: int = 3
    failure_window_s: float = 600.0


class EngineError(Exception):
    """The engine refused a request or did not answer it."""


class _Control:
    """One connection to the control socket: a JSON line out, a JSON line back."""

    def __init__(self, path: Path, timeout_s: float) -> None:
        self._path = path
        self._timeout_s = timeout_s
        self._sock: socket.socket | None = None
        self._pending = b""

    def call(self, cmd: str, **fields: Any) -> dict[str, Any]:
        try:
            if self._sock is None:
                self._sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                self._sock.settimeout(self._timeout_s)
                self._sock.connect(str(self._path))
            self._sock.sendall(json.dumps({"cmd": cmd, **fields}).encode() + b"\n")
            reply = json.loads(self._read_line())
        except (OSError, ValueError) as exc:
            # The connection may still hold a late answer to this request, which
            # the next one would then take for its own.
            self.close()
            raise EngineError(f"{cmd}: {exc}") from exc
        if not reply.get("ok"):
            raise EngineError(f"{cmd}: {reply.get('error', 'refused')}")
        return reply

    def _read_line(self) -> bytes:
        deadline = time.monotonic() + self._timeout_s
        while b"\n" not in self._pending:
            if time.monotonic() > deadline:
                raise OSError("no answer in time")
            chunk = self._sock.recv(65536)
            if not chunk:
                raise OSError("the engine closed the connection")
            self._pending += chunk
        line, _, self._pending = self._pending.partition(b"\n")
        return line

    def close(self) -> None:
        if self._sock is not None:
            self._sock.close()
        self._sock = None
        self._pending = b""


def _is_address(host: str) -> bool:
    try:
        ipaddress.IPv4Address(host)
    except ValueError:
        return False
    return True


class GoDatapath:
    """DatapathPort over the Go engine, or over Python once it has given up."""

    def __init__(
        self,
        local_bind: tuple[str, int],
        engine: GoEngine,
        fallback: Callable[[], Any],
        *,
        reorder_deadline_ms: int = 250,
        max_reorder_deadline_ms: int | None = None,
        overtake_max_bytes: int = 0,
        deliver_at_once_on_one_leg: bool = False,
        first_max_kbps: int = 0,
        roam: bool = False,
        classifier: ClassifierConfig | None = None,
        duplicate_fanout: int = 2,
        adaptive_duplicate_loss_pct: float = 10.0,
        auth_level: Any = "off",
        identity: Any = None,
    ) -> None:
        if roam:
            raise ValueError("transport_roam is for the home end; the Go datapath cannot do it")
        self._engine = engine
        self._fallback = fallback
        self._argv = self._command(
            local_bind,
            reorder_deadline_ms,
            max_reorder_deadline_ms,
            overtake_max_bytes,
            deliver_at_once_on_one_leg,
            first_max_kbps,
            classifier or ClassifierConfig(),
            duplicate_fanout,
            adaptive_duplicate_loss_pct,
            str(auth_level),
            identity,
        )
        # Guards everything below. Held across a control call, which is bounded
        # by call_timeout_s and is not attempted while the engine is not up.
        self._lock = threading.RLock()
        self._control = _Control(engine.socket_path, engine.call_timeout_s)
        self._links: dict[int, dict[str, Any]] = {}
        self._endpoints: dict[int, LinkEndpoint] = {}
        # Legs that wait in the engine for a takeover. The agent does not count
        # them as links, and the entry in _links wins while a leg is in both.
        self._reserves: dict[int, dict[str, Any]] = {}
        self._reserve_left_out = False
        self._applied = True  # whether the engine took the last list
        self._proc: subprocess.Popen | None = None
        self._up = False
        self._closed = threading.Event()
        self._python: Any = None
        self._reply: dict[str, Any] = {}
        self._reply_at = time.monotonic()

    def _command(
        self,
        local_bind: tuple[str, int],
        reorder_ms: int,
        max_reorder_ms: int | None,
        overtake_max_bytes: int,
        deliver_at_once_on_one_leg: bool,
        first_max_kbps: int,
        classifier: ClassifierConfig,
        fanout: int,
        loss_pct: float,
        auth: str,
        identity: Any,
    ) -> list[str]:
        def flag(on: bool) -> str:
            return "true" if on else "false"

        argv = [
            str(self._engine.binary),
            "-role=travel",
            f"-control-socket={self._engine.socket_path}",
            f"-local-port={local_bind[1]}",
            f"-reorder-deadline={reorder_ms}ms",
            f"-overtake-max-bytes={overtake_max_bytes}",
            f"-deliver-at-once-on-one-leg={flag(deliver_at_once_on_one_leg)}",
            f"-first-max-kbps={first_max_kbps}",
            f"-takeover-after={self._engine.takeover_after_ms}ms",
            f"-duplicate={flag(classifier.duplicate_enabled)}",
            f"-duplicate-max-bytes={classifier.duplicate_max_bytes}",
            f"-duplicate-all={flag(classifier.duplicate_all)}",
            f"-duplicate-fanout={fanout}",
            f"-adaptive-duplicate-loss-pct={loss_pct}",
            f"-memory-limit-mib={self._engine.memory_limit_mib}",
            "-stats-interval=0",
            "-exit-on-stdin-close",
        ]
        if max_reorder_ms is not None:
            argv.append(f"-max-reorder-deadline={max_reorder_ms}ms")
        if identity is not None:
            # The path, never the key: a command line is readable by every user.
            argv += [
                f"-auth={auth}",
                f"-auth-key-file={self._engine.auth_key_file}",
                f"-auth-peer-id={identity.client_id}",
            ]
        return argv

    @property
    def engine(self) -> str:
        """Which engine moves the packets now."""
        return "go" if self._python is None else "python"

    # ---- link sync -------------------------------------------------------

    def add_link(self, link: LinkEndpoint) -> bool:
        with self._lock:
            if self._python is not None:
                return self._python.add_link(link)
            if not self._up:
                return False  # the agent asks again on its next pass
            if not _is_address(link.remote[0]):
                # The engine takes addresses alone. A name would hold up the links
                # that need none, for as long as the resolver takes (#844).
                return False
            self._endpoints[link.path_id] = link
            self._links[link.path_id] = self._spec(link)
            # A leg that did not come up is not kept: the agent believes the
            # answer, and would never ask for its removal.
            if self._sync() and str(link.path_id) in self._reply.get("legs", {}):
                if self._reply["legs"][str(link.path_id)]["linked"]:
                    return True
            log.warning("link %s: the engine could not bring it up; skipping", link.name)
            self._discard(link.path_id)
            return False

    @staticmethod
    def _spec(link: LinkEndpoint, *, reserve: bool = False) -> dict[str, Any]:
        return {
            "path_id": link.path_id,
            "name": link.name,
            "device": link.device or "",
            "remote": f"{link.remote[0]}:{link.remote[1]}",
            "weight": max(0, int(link.weight)),
            "healthy": True,
            "max_kbps": link.max_kbps,
            "reserve": reserve,
        }

    def set_reserves(self, links: list[LinkEndpoint]) -> None:
        """The legs the engine may bring in by itself, replacing the last set."""
        with self._lock:
            known = [link for link in links if _is_address(link.remote[0])]
            self._reserve_left_out = len(known) < len(links)
            reserves = {link.path_id: self._spec(link, reserve=True) for link in known}
            if reserves != self._reserves:
                self._reserves = reserves
                if self._python is None:
                    self._sync(refresh=False)

    def _discard(self, path_id: int) -> None:
        self._links.pop(path_id, None)
        self._endpoints.pop(path_id, None)

    def remove_link(self, path_id: int) -> None:
        with self._lock:
            if self._python is not None:
                self._python.remove_link(path_id)
            elif path_id in self._links:
                self._discard(path_id)
                self._sync()

    def forget_link(self, path_id: int) -> None:
        with self._lock:
            if self._python is not None:
                self._python.forget_link(path_id)
            elif self._try("forget_link", path_id=path_id) is not None:
                self._refresh()

    def set_link_weight(self, path_id: int, weight: int) -> None:
        with self._lock:
            if self._python is not None:
                self._python.set_link_weight(path_id, weight)
            else:
                weight = max(0, int(weight))
                if path_id in self._links and self._links[path_id]["weight"] != weight:
                    self._links[path_id]["weight"] = weight
                    self._sync(refresh=False)

    def set_link_health(self, path_id: int, healthy: bool) -> None:
        with self._lock:
            if self._python is not None:
                self._python.set_link_health(path_id, healthy)
            elif path_id in self._links:
                self._links[path_id]["healthy"] = bool(healthy)
                # Sent even when it is what was last asked for. The engine
                # changes a leg's health by itself, on a send error or on a frame
                # received, and the agent's view has to win on every pass.
                self._sync(refresh=False)

    def send_keepalives(self) -> None:
        with self._lock:
            if self._python is not None:
                self._python.send_keepalives()
            elif self._sync(refresh=False):
                self._try("keepalives")

    # ---- the control socket ----------------------------------------------

    def _try(self, cmd: str, **fields: Any) -> dict[str, Any] | None:
        """One call, or None. Requires the lock.

        A failure only marks the engine as not answering. The supervisor decides
        what that means, and sends the whole link set again if it recovers.
        """
        if not self._up:
            return None
        try:
            return self._control.call(cmd, **fields)
        except EngineError as exc:
            log.warning("go datapath: %s", exc)
            self._up = False
            return None

    @property
    def links_applied(self) -> bool:
        """Whether the engine runs the links it was last given."""
        with self._lock:
            return self._python is not None or (self._applied and not self._reserve_left_out)

    def _sync(self, *, refresh: bool = True) -> bool:
        self._applied = False
        if not self._up:
            return False
        try:
            self._control.call("sync_links", links=list({**self._reserves, **self._links}.values()))
        except EngineError as exc:
            # A refusal (one bad address refuses the whole set) is not a dead
            # engine, so the engine stays up and the next pass tries again.
            log.warning("go datapath: %s", exc)
            return False
        self._applied = True
        return not refresh or self._refresh()

    def _refresh(self) -> bool:
        reply = self._try("stats")
        if reply is None:
            return False
        stats, legs = reply.get("stats"), reply.setdefault("legs", {})
        if not (
            isinstance(stats, dict)
            and isinstance(legs, dict)
            and all(isinstance(leg, dict) and _LEG_FIELDS <= leg.keys() for leg in legs.values())
        ):
            # Not the program this package was built with. The supervisor counts
            # it as an engine that does not answer.
            log.warning("go datapath: the stats reply lacks what the agent needs")
            self._up = False
            return False
        stats.pop("paths", None)  # not in the Python document
        self._reply, self._reply_at = reply, time.monotonic()
        return True

    def _facts(self) -> tuple[dict[str, Any], float]:
        """The last reply and its age. Requires the lock.

        One status pass asks a dozen questions, so an answer is used for a
        quarter of a second. While the engine is away the last answer ages, and
        its legs read as silent for longer and longer, which is the truth.
        """
        if time.monotonic() - self._reply_at > 0.25:
            self._refresh()
        return self._reply, time.monotonic() - self._reply_at

    def _leg(self, path_id: int, field: str) -> Any:
        with self._lock:
            reply, _ = self._facts()
            return reply.get("legs", {}).get(str(path_id), {}).get(field)

    # ---- link facts ------------------------------------------------------

    def link_bytes(self) -> dict[int, tuple[int, int]]:
        with self._lock:
            if self._python is not None:
                return self._python.link_bytes()
            reply, _ = self._facts()
            return {
                int(path_id): (leg["tx_bytes"], leg["rx_bytes"])
                for path_id, leg in reply.get("legs", {}).items()
                if leg["tx_bytes"] or leg["rx_bytes"]
            }

    def link_rtt_ms(self, path_id: int) -> float | None:
        if self._python is not None:
            return self._python.link_rtt_ms(path_id)
        return self._leg(path_id, "rtt_ms")

    def link_reply_id(self, path_id: int) -> int | None:
        if self._python is not None:
            return self._python.link_reply_id(path_id)
        return self._leg(path_id, "reply_id")

    def link_rx_age_s(self, path_id: int) -> float | None:
        if self._python is not None:
            return self._python.link_rx_age_s(path_id)
        with self._lock:
            age = self._leg(path_id, "rx_age_s")
            return None if age is None else age + time.monotonic() - self._reply_at

    def link_loss_pct(self, path_id: int) -> float | None:
        if self._python is not None:
            return self._python.link_loss_pct(path_id)
        return self._leg(path_id, "loss_pct")

    def link_loss_resolution_pct(self, path_id: int) -> float | None:
        if self._python is not None:
            return self._python.link_loss_resolution_pct(path_id)
        return self._leg(path_id, "loss_resolution_pct")

    # ---- stats -----------------------------------------------------------

    def stats_dict(self) -> dict[str, object]:
        with self._lock:
            if self._python is not None:
                return self._python.stats_dict()
            reply, age = self._facts()
            stats = dict(
                reply.get("stats") or {"links": 0, "healthy": 0, "client_payload_bytes": 0}
            )
            if not self._up:
                stats["healthy"] = 0
            for clock in ("client_idle_s", "peer_silent_s"):
                stats[clock] = round(stats.get(clock, 0.0) + age, 1)
            return stats

    def client_idle_for_s(self) -> float:
        if self._python is not None:
            return self._python.client_idle_for_s()
        return float(self.stats_dict()["client_idle_s"])

    @property
    def reassembler(self) -> Any:
        """The delivery counters, in the shape the route gate reads."""
        if self._python is not None:
            return self._python.reassembler
        counters = {"delivered": 0, "delivered_bytes": 0}
        counters.update(self.stats_dict().get("reassembly") or {})
        return SimpleNamespace(stats=SimpleNamespace(**counters))

    # ---- lifecycle -------------------------------------------------------

    def run(self) -> None:
        """Keep the engine running until close(), or until Python takes over."""
        failures: collections.deque[float] = collections.deque()
        while not self._closed.is_set():
            startable = True
            try:
                reason = self._run_engine()
            except OSError as exc:
                # No binary, or one this machine cannot run. Another attempt
                # would end the same way.
                startable, reason = False, f"cannot start: {exc}"
            finally:
                self._stop_engine()
            if self._closed.is_set():
                return
            now = time.monotonic()
            failures.append(now)
            while now - failures[0] > self._engine.failure_window_s:
                failures.popleft()
            if not startable or len(failures) >= self._engine.max_failures:
                self._run_python(reason, len(failures))
                return
            log.warning("go datapath stopped (%s); restarting it", reason)
            self._closed.wait(self._engine.restart_delay_s)

    def _run_engine(self) -> str:
        """Start one engine and watch it. Returns why it is no longer usable."""
        with self._lock:
            if self._closed.is_set():
                return "closed"
            # Fixed arguments and no shell; the binary is the one shipped with
            # this package.
            proc = subprocess.Popen(  # noqa: S603
                self._argv,
                stdin=subprocess.PIPE,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
            )
            self._proc = proc
        threading.Thread(
            target=self._forward_log, args=(proc.stderr,), name="zippie-go-log", daemon=True
        ).start()

        # Its own connection, so a hung engine blocks this thread and not the
        # control loop, which waits on the lock.
        pinger = _Control(self._engine.socket_path, self._engine.call_timeout_s)
        try:
            return self._watch(proc, pinger)
        finally:
            pinger.close()

    def _watch(self, proc: subprocess.Popen, pinger: _Control) -> str:
        deadline = time.monotonic() + self._engine.start_timeout_s
        while not self._answers(pinger):
            if proc.poll() is not None:
                return f"exited with status {proc.returncode} while starting"
            if time.monotonic() > deadline:
                return "never answered its control socket"
            if self._closed.wait(0.02):
                return "closed"
        log.info("go datapath running (pid %d)", proc.pid)

        missed = 0
        while not self._closed.wait(self._engine.poll_s):
            if proc.poll() is not None:
                return f"exited with status {proc.returncode}"
            missed = 0 if self._answers(pinger) else missed + 1
            if missed >= self._engine.max_missed_polls:
                return "stopped answering its control socket"
            rss = _rss_mib(proc.pid)
            if rss > self._engine.max_rss_mib:
                return f"uses {rss} MiB, over the limit of {self._engine.max_rss_mib}"
        return "closed"

    def _answers(self, pinger: _Control) -> bool:
        """Ping the engine, and bring it up to date if it was away."""
        try:
            pinger.call("ping")
            answered = True
        except EngineError as exc:
            log.debug("go datapath: %s", exc)
            answered = False
        with self._lock:
            was_up, self._up = self._up, answered
            if answered and not was_up:
                self._sync()
            return self._up

    def _run_python(self, reason: str, failures: int) -> None:
        while not self._closed.is_set():
            try:
                transport = self._fallback()
            except OSError as exc:
                log.error("the Python datapath cannot start: %s; trying again", exc)
                self._closed.wait(self._engine.restart_delay_s)
                continue
            with self._lock:
                if self._closed.is_set():
                    transport.close()
                    return
                for path_id, link in self._endpoints.items():
                    if transport.add_link(link):
                        transport.set_link_weight(path_id, self._links[path_id]["weight"])
                        transport.set_link_health(path_id, self._links[path_id]["healthy"])
                self._python = transport
            log.error(
                "go datapath failed %d time(s), last: %s; the Python datapath carries the bond"
                " until the agent restarts",
                failures,
                reason,
            )
            transport.run()
            return

    @staticmethod
    def _forward_log(stream: Any) -> None:
        with stream:
            for line in stream:
                log.info("engine: %s", line.decode("utf-8", "replace").rstrip())

    def _stop_engine(self) -> None:
        with self._lock:
            proc, self._proc = self._proc, None
            self._up = False
            self._control.close()
            if proc is None:
                return
            proc.terminate()
            proc.stdin.close()
            try:
                proc.wait(timeout=2)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
            # A killed engine leaves its socket behind.
            self._engine.socket_path.unlink(missing_ok=True)

    def close(self) -> None:
        self._closed.set()
        self._stop_engine()
        with self._lock:
            if self._python is not None:
                self._python.close()


def _rss_mib(pid: int) -> int:
    """Resident memory, or 0 where the kernel does not say (no /proc)."""
    try:
        pages = int(Path(f"/proc/{pid}/statm").read_text(encoding="ascii").split()[1])
    except (OSError, IndexError):
        return 0
    return pages * os.sysconf("SC_PAGE_SIZE") // _MIB
