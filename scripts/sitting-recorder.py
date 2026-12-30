#!/usr/bin/env python3
"""Read-only sitting recorder for travel router and phone field sessions (#699).

Run one line without options from a laptop on the router's Wi-Fi:

    python3 scripts/sitting-recorder.py

Reads open HTTP endpoints only (router `/api/status` needs no sign-in per
travel/bond-agent/zippie/console.py; hub `/api/nodes` needs no sign-in per
hub/hub.py). Reads `router_url=` (one URL or comma-separated candidate URLs,
such as clean OpenWrt and factory addresses) and `hub_url=` from
`~/.config/zippie/sitting-recorder.conf` (prepared outside the public repo),
or from `ZIPPIE_ROUTER_STATUS_URL` / `ZIPPIE_HUB_NODES_URL` / CLI flags.
Prints `HUB NOT READ` loudly when no hub URL is configured.

Writes one scrubbed JSON object per line to a `.txt` file in `~/Downloads`
(flushed after every line so closing the laptop loses nothing), prints a plain
progress line every 30 s, keeps macOS awake with `caffeinate` when available,
and records any sleep gap in seconds.

WHAT THIS RECORDER CAPTURES vs WHAT NEEDS A SECOND SOURCE
---------------------------------------------------------
Captured by this recorder (router `/api/status` every 5 s, hub `/api/nodes` every 60 s):
  - #290: ethernet `never_handshaked`, `rx_bytes` / `link_rx_bytes`
  - #488: metered legs damped while wired free leg carries (`cost_class`, `effective_weight`, `contributing`)
  - #324: `metered_while_free` in status (log line `carrying while free leg` needs router `logread`)
  - #675, #660, #658, #686, #691, #668, #671, #670, muster#392: hub `/api/nodes`
    `bond`, `carrying`, `staleMs`, `unreachable`, `relay_state`, `withdraw_reason`,
    `missing`, `never_seen`, `idle_on_wifi_s`, leg RTT, TX/RX counters, `leg_report`, stable leg IDs
  - #699: phone `rtt_ms` over 13+ minutes
  - #86: `shed_for_latency`, `rtt_tail_ms`, `rtt_ms`, `loss_pct`
  - #733: `datapath_engine` (`go` vs `python`)
  - #734, #668: `uptime_s` (router restart detection), `idle_phones`
  - #797, #816: `transport.takeovers` and `transport.sent_first` counters

Not in `/api/status` or `/api/nodes` (needs a second source):
  - Router syslog (`logread | grep zippie`): #748, #324 log line, #132 (24h route flip), #785
  - 1-second bond ping during drive: #797 (5s status poll cannot prove <2s gap)
  - Throughput / voice tests: #733 (Go vs Python download), #816 (voice delay)
  - Phone screens / Android `adb`: #152, #137 (Xcode/iOS console), #779, #815, muster#262, muster#195
  - Home-end pod log: #828 (merge -> pod restart -> first refused request)
  - Router SSH checks: #641 (`sysupgrade -l`), #688 (post-sysupgrade), #165, #344
"""

from __future__ import annotations

import argparse
import datetime as dt
import http.client
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import urlparse
from urllib.request import urlopen

DEFAULT_INTERVAL_S = 5.0
DEFAULT_HUB_INTERVAL_S = 60.0
DEFAULT_PROGRESS_EVERY_S = 30.0
HTTP_TIMEOUT_S = 5.0

SAFE_HEX_RE = re.compile(r"^[0-9a-fA-F]{4,64}$")
SAFE_KINDS = frozenset(
    {
        "ethernet",
        "cellular",
        "wifi",
        "satellite",
        "phone",
        "usb",
        "router",
        "client",
        "free",
        "unlimited",
        "throttle_ok",
        "metered",
        "expensive",
        "unknown",
    }
)
# Closed allowlists copied from travel/bond-agent/zippie/dynamic.py:273-298.
LEG_REPORT_STATES = frozenset(
    {
        "carrying",
        "ready_idle",
        "cellular_not_ready",
        "dropped_upstream",
        "listener_not_ready",
        "paused",
        "stopped",
    }
)
LEG_REPORT_REASONS = frozenset(
    {
        "cellular_unusable",
        "cellular_lost",
        "dropped_upstream",
        "listener_failed",
        "budget_spent",
        "roaming",
        "other",
        "stopped_by_owner",
        "other_vpn_active",
        "wifi_changed",
        "configuration_changed",
        "relay_failed",
        "stopped_by_system",
    }
)
SAFE_STATES = (
    frozenset(
        {
            "up",
            "down",
            "carrying",
            "standby",
            "probing",
            "probation",
            "shed",
            "parked",
            "unknown",
            "dropped",
            "withdrawn",
            "cannot_see_router",
            "idle",
            "active",
            "ready",
            "unhealthy",
            "healthy",
            "degraded",
            "ok",
            "packet",
            "route",
            "python",
            "go",
            "bond",
            "failover",
            "prefer",
            "aggregate",
            "redundant",
            "damped",
            "out",
            "bypassed",
            "silent",
            "heartbeat_only",
            "on_wifi_relay_stopped",
            "off_by_choice",
            "missing",
            "never_seen",
            "announced",
            "connected",
        }
    )
    | LEG_REPORT_STATES
)

EXPECTED_ROUTER_TOP = (
    "build",
    "datapath_engine",
    "uptime_s",
    "paths",
    "metered_while_free",
    "transport",
)
EXPECTED_ROUTER_PATH = (
    "cost_class",
    "activity",
    "never_handshaked",
    "rx_bytes",
    "tx_bytes",
    "link_rx_bytes",
    "link_tx_bytes",
    "rx_bps",
    "tx_bps",
    "rtt_ms",
    "rtt_tail_ms",
    "loss_pct",
    "shed_for_latency",
    "contributing",
    "in_bond",
    "effective_weight",
    "on_probation",
    "no_reply_elapsed_s",
)
EXPECTED_HUB_NODE = ("bond", "carrying", "staleMs", "unreachable", "legs")

_PATH_ENUM_FIELDS = (
    ("cost_class", SAFE_KINDS),
    ("activity", SAFE_STATES),
    ("state", SAFE_STATES),
    ("relay_state", SAFE_STATES),
    ("withdraw_reason", LEG_REPORT_REASONS),
)
_PATH_BOOL_FIELDS = (
    "contributing",
    "in_bond",
    "never_handshaked",
    "shed_for_latency",
    "on_probation",
    "evicted",
    "dynamic",
    "missing",
    "never_seen",
)
_PATH_NUM_FIELDS = (
    "effective_weight",
    "rx_bytes",
    "tx_bytes",
    "link_rx_bytes",
    "link_tx_bytes",
    "rx_bps",
    "tx_bps",
    "rtt_ms",
    "rtt_tail_ms",
    "loss_pct",
    "no_reply_elapsed_s",
    "lease_s",
    "idle_on_wifi_s",
)


class IdTable:
    """Assigns stable anonymized IDs (`leg-1`, `node-1`, ...) for a whole sitting."""

    def __init__(self, prefix: str) -> None:
        self._prefix = prefix
        self._map: dict[str, str] = {}

    def id_for(self, raw: object) -> str:
        key = str(raw) if raw is not None and str(raw) != "" else "_anon"
        existing = self._map.get(key)
        if existing is not None:
            return existing
        assigned = f"{self._prefix}-{len(self._map) + 1}"
        self._map[key] = assigned
        return assigned


def _safe_hex(val: object) -> str | None:
    if isinstance(val, str) and SAFE_HEX_RE.match(val):
        return val
    return None


def _safe_enum(val: object, allowed: frozenset[str]) -> str | None:
    if val is None:
        return None
    if isinstance(val, str):
        low = val.strip().lower()
        if low in allowed:
            return low
    return "other"


def _safe_bool(val: object) -> bool | None:
    return val if isinstance(val, bool) else None


def _safe_num(val: object) -> int | float | None:
    if isinstance(val, bool):
        return None
    if isinstance(val, (int, float)):
        return val
    return None


def _project_leg_report(raw: object) -> dict[str, str] | None:
    if not isinstance(raw, dict):
        return None
    out: dict[str, str] = {}
    if "state" in raw:
        st = _safe_enum(raw.get("state"), LEG_REPORT_STATES)
        if st is not None:
            out["state"] = st
    if "reason" in raw:
        rs = _safe_enum(raw.get("reason"), LEG_REPORT_REASONS)
        if rs is not None:
            out["reason"] = rs
    return out or None


def _project_path(raw: dict[str, Any], legs: IdTable) -> dict[str, Any]:
    raw_id = (
        raw.get("name") or raw.get("id") or raw.get("iface") or raw.get("interface")
    )
    out: dict[str, Any] = {"leg": legs.id_for(raw_id)}
    for key, allowed in _PATH_ENUM_FIELDS:
        if raw.get(key) is not None:
            out[key] = _safe_enum(raw.get(key), allowed)
    for key in _PATH_BOOL_FIELDS:
        b = _safe_bool(raw.get(key))
        if b is not None:
            out[key] = b
    for key in _PATH_NUM_FIELDS:
        if key not in raw:
            continue
        val = raw.get(key)
        if val is None:
            out[key] = None
        else:
            num = _safe_num(val)
            if num is not None:
                out[key] = num
    lr = _project_leg_report(raw.get("leg_report"))
    if lr is not None:
        out["leg_report"] = lr
    return out


def _project_build(raw: object) -> dict[str, str] | None:
    if not isinstance(raw, dict):
        return None
    build: dict[str, str] = {}
    for key in ("commit", "fingerprint"):
        val = _safe_hex(raw.get(key))
        if val is not None:
            build[key] = val
    return build or None


def _project_transport(raw: object) -> dict[str, int | float] | None:
    if not isinstance(raw, dict):
        return None
    out: dict[str, int | float] = {}
    for key in ("takeovers", "sent_first"):
        num = _safe_num(raw.get(key))
        if num is not None:
            out[key] = num
    return out or None


def _project_withdrawn(raw: object, legs: IdTable) -> list[dict[str, Any]] | None:
    if not isinstance(raw, list):
        return None
    out: list[dict[str, Any]] = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        entry: dict[str, Any] = {"leg": legs.id_for(item.get("name"))}
        lr = _project_leg_report(item.get("leg_report"))
        if lr is not None:
            entry["leg_report"] = lr
        out.append(entry)
    return out


def project_router_status(payload: dict[str, Any], legs: IdTable) -> dict[str, Any]:
    """Strict allowlist projection of router `/api/status` (never includes home_ip)."""
    out: dict[str, Any] = {}
    build = _project_build(payload.get("build"))
    if build is not None:
        out["build"] = build
    cfg_sha = _safe_hex(payload.get("config_repo_sha256"))
    if cfg_sha is not None:
        out["config_repo_sha256"] = cfg_sha
    for key in ("mode", "datapath", "datapath_engine"):
        if payload.get(key) is not None:
            out[key] = _safe_enum(payload.get(key), SAFE_STATES)
    for key in ("uptime_s", "legs_carrying", "legs_in_bond", "legs_total"):
        num = _safe_num(payload.get(key))
        if num is not None:
            out[key] = num
    tr = _project_transport(payload.get("transport"))
    if tr is not None:
        out["transport"] = tr
    mwf = payload.get("metered_while_free")
    if isinstance(mwf, list):
        out["metered_while_free"] = [legs.id_for(x) for x in mwf if x is not None]
    paths_raw = payload.get("paths")
    if "paths" in payload and not isinstance(paths_raw, list):
        raise ValueError("paths is not a list")
    if isinstance(paths_raw, list):
        out["paths"] = [
            _project_path(p, legs) for p in paths_raw if isinstance(p, dict)
        ]
    idle_raw = payload.get("idle_phones")
    if isinstance(idle_raw, list):
        out["idle_phones"] = [
            {"leg": legs.id_for(x.get("name")), "age_s": _safe_num(x.get("age_s"))}
            for x in idle_raw
            if isinstance(x, dict)
        ]
    wl = _project_withdrawn(payload.get("withdrawn_legs"), legs)
    if wl is not None:
        out["withdrawn_legs"] = wl
    return out


def _project_hub_node(
    item: dict[str, Any], nodes: IdTable, legs: IdTable
) -> dict[str, Any]:
    raw_nid = item.get("name") or item.get("id") or item.get("node")
    entry: dict[str, Any] = {"node": nodes.id_for(raw_nid)}
    if item.get("kind") is not None:
        entry["kind"] = _safe_enum(item.get("kind"), SAFE_KINDS)
    if item.get("bond") is not None:
        entry["bond"] = _safe_enum(item.get("bond"), SAFE_STATES)
    for key in ("unreachable", "reachable", "degraded"):
        b = _safe_bool(item.get(key))
        if b is not None:
            entry[key] = b
    for key in ("carrying", "staleMs"):
        num = _safe_num(item.get(key))
        if num is not None:
            entry[key] = num
    raw_legs = item.get("legs")
    if isinstance(raw_legs, list):
        entry["legs"] = [
            _project_path(lg, legs) for lg in raw_legs if isinstance(lg, dict)
        ]
    return entry


def project_hub_nodes(
    payload: dict[str, Any], nodes: IdTable, legs: IdTable
) -> dict[str, Any]:
    """Strict allowlist projection of hub `/api/nodes` (camelCase node keys)."""
    raw_nodes = payload.get("nodes")
    if "nodes" in payload and not isinstance(raw_nodes, list):
        raise ValueError("nodes is not a list")
    if not isinstance(raw_nodes, list):
        return {"nodes": []}
    return {
        "nodes": [
            _project_hub_node(item, nodes, legs)
            for item in raw_nodes
            if isinstance(item, dict)
        ]
    }


def missing_router_fields(raw: dict[str, Any]) -> list[str]:
    missing = [k for k in EXPECTED_ROUTER_TOP if k not in raw]
    paths = raw.get("paths")
    if "paths" in raw and not isinstance(paths, list):
        missing.append("paths(not-list)")
    elif isinstance(paths, list) and paths and isinstance(paths[0], dict):
        first = paths[0]
        missing.extend(f"paths[].{k}" for k in EXPECTED_ROUTER_PATH if k not in first)
    return missing


def missing_hub_fields(raw: dict[str, Any]) -> list[str]:
    nodes = raw.get("nodes")
    if not isinstance(nodes, list):
        return ["nodes"]
    if not nodes or not isinstance(nodes[0], dict):
        return []
    first = nodes[0]
    return [f"nodes[].{k}" for k in EXPECTED_HUB_NODE if k not in first]


def validate_url(url: str) -> bool:
    parsed = urlparse(url)
    return parsed.scheme in {"http", "https"} and bool(parsed.netloc)


def detect_sleep_gap(wall_delta: float, mono_delta: float, interval: float) -> float:
    gap = wall_delta - mono_delta
    if gap > max(interval, 5.0):
        return round(gap, 1)
    return 0.0


def default_output_path(home: Path | None = None, now_ts: float | None = None) -> Path:
    base = (home if home is not None else Path.home()) / "Downloads"
    stamp = dt.datetime.fromtimestamp(
        time.time() if now_ts is None else now_ts, tz=dt.timezone.utc
    ).strftime("%Y%m%d-%H%M%S")
    return base / f"zippie-sitting-{stamp}.txt"


def read_conf_value(key: str, home: Path | None = None) -> str:
    """Read `key=value` from `~/.config/zippie/sitting-recorder.conf`."""
    conf = (
        home if home is not None else Path.home()
    ) / ".config/zippie/sitting-recorder.conf"
    if not conf.exists():
        return ""
    try:
        for line in conf.read_text(encoding="utf-8").splitlines():
            if line.startswith(f"{key}="):
                return line.partition("=")[2].strip()
    except OSError:
        return ""
    return ""


def resolve_router_urls(cli_url: str, home: Path | None = None) -> tuple[str, ...]:
    raw = cli_url.strip() or os.environ.get("ZIPPIE_ROUTER_STATUS_URL", "").strip()
    if not raw:
        raw = read_conf_value("router_url", home=home)
    if not raw:
        return ()
    return tuple(part.strip() for part in raw.split(",") if part.strip())


def resolve_hub_url(cli_url: str, home: Path | None = None) -> str:
    raw = cli_url.strip() or os.environ.get("ZIPPIE_HUB_NODES_URL", "").strip()
    return raw or read_conf_value("hub_url", home=home)


def fetch_json(
    url: str, timeout: float = HTTP_TIMEOUT_S
) -> tuple[dict[str, Any] | None, str | None]:
    try:
        with urlopen(url, timeout=timeout) as resp:  # noqa: S310 - scheme validated before call
            data = json.load(resp)
    except (
        HTTPError,
        URLError,
        http.client.HTTPException,
        TimeoutError,
        OSError,
        ValueError,
        UnicodeError,
    ) as exc:
        return None, type(exc).__name__
    if not isinstance(data, dict):
        return None, "NotObject"
    return data, None


def pick_router_url(
    candidates: tuple[str, ...],
) -> tuple[str, dict[str, Any] | None, str | None]:
    """Try candidate router URLs in order; return the first that answers."""
    last_err: str | None = None
    for url in candidates:
        data, err = fetch_json(url)
        if data is not None:
            return url, data, None
        last_err = err
    return candidates[0], None, last_err


def _utc_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _start_caffeinate() -> subprocess.Popen[bytes] | None:
    if sys.platform != "darwin":
        return None
    exe = shutil.which("caffeinate")
    if not exe:
        return None
    try:
        return subprocess.Popen(  # noqa: S603 - fixed system utility
            [exe, "-i", "-w", str(os.getpid())],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    except OSError:
        return None


@dataclass
class RunConfig:
    router_urls: tuple[str, ...]
    hub_url: str
    out_path: Path
    interval: float
    hub_interval: float
    progress_every: float
    duration: float


class _RecorderSession:
    """Mutable state for one sitting recording loop."""

    def __init__(self, cfg: RunConfig, fh: Any) -> None:
        self.cfg = cfg
        self.fh = fh
        self.legs = IdTable("leg")
        self.nodes = IdTable("node")
        self.lines_written = 0
        self.total_missing_s = 0.0
        self.router_state = "waiting"
        self.hub_state = "HUB NOT READ" if not cfg.hub_url else "waiting"
        self.last_err: dict[str, str | None] = {"router": None, "hub": None}
        self.err_suppressed: dict[str, int] = {"router": 0, "hub": 0}
        self.checked_fields: dict[str, bool] = {"router": False, "hub": False}
        self.active_router_url: str | None = (
            cfg.router_urls[0] if len(cfg.router_urls) == 1 else None
        )

    def write_line(self, obj: dict[str, Any]) -> None:
        self.fh.write(json.dumps(obj, separators=(",", ":")) + "\n")
        self.fh.flush()
        self.lines_written += 1

    def flush_error_summary(self, source: str) -> None:
        if self.last_err[source] is not None and self.err_suppressed[source] > 0:
            self.write_line(
                {
                    "ts": _utc_iso(),
                    "type": "error_summary",
                    "source": source,
                    "error": self.last_err[source],
                    "suppressed": self.err_suppressed[source],
                }
            )

    def record_source(
        self,
        source: str,
        err: str | None,
        raw: dict[str, Any] | None,
        payload: dict[str, Any] | None,
    ) -> str:
        if err is not None:
            if self.last_err[source] == err:
                self.err_suppressed[source] += 1
            else:
                self.last_err[source] = err
                self.err_suppressed[source] = 0
                self.write_line(
                    {"ts": _utc_iso(), "type": "error", "source": source, "error": err}
                )
            return f"{source} unreachable"
        self.flush_error_summary(source)
        self.last_err[source] = None
        self.err_suppressed[source] = 0
        assert raw is not None and payload is not None
        if not self.checked_fields[source]:
            self.checked_fields[source] = True
            miss = (
                missing_router_fields(raw)
                if source == "router"
                else missing_hub_fields(raw)
            )
            if miss:
                self.write_line(
                    {
                        "ts": _utc_iso(),
                        "type": "missing_fields",
                        "source": source,
                        "missing": miss,
                    }
                )
                print(
                    f"warning: {source} missing expected fields: {', '.join(miss)}",
                    flush=True,
                )
        self.write_line({"ts": _utc_iso(), "type": source, **payload})
        return f"{source} answers"

    def poll_router(self) -> None:
        if self.active_router_url is None:
            found_url, r_data, r_err = pick_router_url(self.cfg.router_urls)
            if r_data is not None:
                self.active_router_url = found_url
                print(f"router answered at {urlparse(found_url).netloc}", flush=True)
        else:
            r_data, r_err = fetch_json(self.active_router_url)
        r_proj = None
        if r_data is not None:
            try:
                r_proj = project_router_status(r_data, self.legs)
            except (KeyError, TypeError, ValueError, AttributeError):
                r_err = "could not read this answer"
        self.router_state = self.record_source("router", r_err, r_data, r_proj)

    def poll_hub(self) -> None:
        h_data, h_err = fetch_json(self.cfg.hub_url)
        h_proj = None
        if h_data is not None:
            try:
                h_proj = project_hub_nodes(h_data, self.nodes, self.legs)
            except (KeyError, TypeError, ValueError, AttributeError):
                h_err = "could not read this answer"
        self.hub_state = self.record_source("hub", h_err, h_data, h_proj)


def _sleep_remaining(cfg: RunConfig, start_mono: float) -> bool:
    if cfg.duration <= 0.0:
        time.sleep(max(0.01, cfg.interval))
        return True
    rem = cfg.duration - (time.monotonic() - start_mono)
    if rem <= 0.0:
        return False
    time.sleep(max(0.01, min(cfg.interval, rem)))
    return True


def run_loop(cfg: RunConfig, stop_flag: list[bool]) -> tuple[int, float]:
    """Poll router and hub until stop_flag[0] or duration expires."""
    start_mono = time.monotonic()
    prev_mono = start_mono
    prev_wall = time.time()
    next_hub = start_mono
    next_progress = start_mono + cfg.progress_every

    with cfg.out_path.open("a", encoding="utf-8") as fh:
        sess = _RecorderSession(cfg, fh)
        while not stop_flag[0]:
            now_mono = time.monotonic()
            now_wall = time.time()
            gap = detect_sleep_gap(
                now_wall - prev_wall, now_mono - prev_mono, cfg.interval
            )
            if gap > 0.0:
                sess.total_missing_s += gap
                sess.write_line(
                    {"ts": _utc_iso(), "type": "sleep_gap", "missing_s": gap}
                )
            prev_mono, prev_wall = now_mono, now_wall

            sess.poll_router()
            if cfg.hub_url and now_mono >= next_hub:
                sess.poll_hub()
                next_hub = now_mono + cfg.hub_interval
            if now_mono >= next_progress:
                print(
                    f"reading, {sess.lines_written} lines, {sess.router_state}, {sess.hub_state}",
                    flush=True,
                )
                next_progress = now_mono + cfg.progress_every
            if not _sleep_remaining(cfg, start_mono):
                break
        sess.flush_error_summary("router")
        sess.flush_error_summary("hub")
        return sess.lines_written, sess.total_missing_s


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Read-only Zippie sitting recorder.")
    parser.add_argument(
        "--router-url",
        default="",
        help="Router /api/status URL (comma-separated allowed).",
    )
    parser.add_argument("--hub-url", default="", help="Optional hub /api/nodes URL.")
    parser.add_argument(
        "--out",
        default="",
        help="Output .txt path (default: ~/Downloads/zippie-sitting-<ts>.txt).",
    )
    parser.add_argument("--interval", type=float, default=DEFAULT_INTERVAL_S)
    parser.add_argument("--hub-interval", type=float, default=DEFAULT_HUB_INTERVAL_S)
    parser.add_argument(
        "--progress-every", type=float, default=DEFAULT_PROGRESS_EVERY_S
    )
    parser.add_argument("--duration", type=float, default=0.0)
    parser.add_argument("--no-caffeinate", action="store_true")
    args = parser.parse_args(argv)

    router_urls = resolve_router_urls(args.router_url)
    if not router_urls:
        print(
            "ROUTER NOT SET (put router_url=... in ~/.config/zippie/sitting-recorder.conf or pass --router-url)",
            file=sys.stderr,
        )
        return 2
    for u in router_urls:
        if not validate_url(u):
            print("invalid --router-url: must be http:// or https://", file=sys.stderr)
            return 2

    hub_url = resolve_hub_url(args.hub_url)
    if hub_url and not validate_url(hub_url):
        print("invalid --hub-url: must be http:// or https://", file=sys.stderr)
        return 2
    if not hub_url:
        print(
            "HUB NOT READ (put hub_url=... in ~/.config/zippie/sitting-recorder.conf)",
            flush=True,
        )

    out_path = Path(args.out) if args.out else default_output_path()
    out_path.parent.mkdir(parents=True, exist_ok=True)

    stop_flag = [False]

    def _on_signal(_signum: int, _frame: Any) -> None:
        stop_flag[0] = True

    signal.signal(signal.SIGINT, _on_signal)
    signal.signal(signal.SIGTERM, _on_signal)

    caff = None if args.no_caffeinate else _start_caffeinate()
    try:
        cfg = RunConfig(
            router_urls=router_urls,
            hub_url=hub_url,
            out_path=out_path,
            interval=args.interval,
            hub_interval=args.hub_interval,
            progress_every=args.progress_every,
            duration=args.duration,
        )
        lines_written, total_missing_s = run_loop(cfg, stop_flag)
    finally:
        if caff is not None:
            caff.terminate()
            try:
                caff.wait(timeout=3)
            except subprocess.TimeoutExpired:
                caff.kill()

    print(
        f"done, {lines_written} lines, missing {round(total_missing_s, 1)}s, file: {out_path}",
        flush=True,
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
