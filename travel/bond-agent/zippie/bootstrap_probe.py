"""Local Android HTTP connectivity-probe responder for no-WAN cold starts (#18).

When the travel router boots with no WAN uplink and no carrying leg yet, Android
handsets that previously validated this SSID probe:
  - HTTP:  http://connectivitycheck.gstatic.com/generate_204
  - HTTPS: https://www.google.com/generate_204

When both probes fail, Android can mark the network NETWORK_VALIDATION_RESULT_INVALID,
tear down the unneeded Wi-Fi association, and disable auto-join with
DISABLED_NO_INTERNET_TEMPORARY / DISABLED_NO_INTERNET_PERMANENT. The companion
app then has no Wi-Fi network to pin its announce socket to (D23), creating a
cold-start deadlock.

While zero legs are carrying, this module:
  1. Writes a dnsmasq drop-in mapping ONLY connectivitycheck.gstatic.com to a
     dedicated RFC 2544 probe address (198.18.0.204) and reloads dnsmasq.
  2. Installs a nat/PREROUTING jump into a dedicated ZIPPIE_PROBE chain that
     redirects br-lan TCP/80 for 198.18.0.204/32 to the zippie console port.
  3. Signals ConsoleHandler to answer GET/HEAD /generate_204 and /gen_204 with
     HTTP 204 No Content and Cache-Control: no-store.

With HTTP passing (204) and HTTPS still failing (www.google.com is never
spoofed), Android may classify the network as PARTIAL_CONNECTIVITY instead of
NO_INTERNET. Confirm association and default-network behavior with a device
capture; the local probe response alone does not establish either. The moment
any leg carries, all artifacts are removed and the console stops answering 204
so the next Android re-probe can test the real endpoints over the live bond.

captive.apple.com is deliberately never overridden so lan-health.sh and
DiagnosticsMeasurer continue to measure real internet reachability.
"""

from __future__ import annotations

import json
import ipaddress
import logging
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlsplit

from zippie import net

log = logging.getLogger("zippie.bootstrap_probe")

DEFAULT_PROBE_HOST = "connectivitycheck.gstatic.com"
DEFAULT_PROBE_IP = "198.18.0.204"
# OpenWrt's dnsmasq init script configures conf-dir=/tmp/dnsmasq.d on tmpfs.
DEFAULT_DNSMASQ_DIR = Path("/tmp/dnsmasq.d")  # noqa: S108  # OpenWrt init-managed dnsmasq include directory on tmpfs.
DEFAULT_DNSMASQ_SERVICE = "/etc/init.d/dnsmasq"
DROPIN_FILENAME = "99-zippie-bootstrap-probe.conf"
PROBE_CHAIN = "ZIPPIE_PROBE"
LAN_IFACE = "br-lan"
_EVERY_ADDRESS = "0.0.0.0"  # noqa: S104  # compared with, never bound here.
PROBE_PATHS = frozenset({"/generate_204", "/gen_204"})

RunCmd = Callable[..., Any]


class _ProbeHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, address: tuple[str, int], handler: type[BaseHTTPRequestHandler], probe: Any):
        self.probe = probe
        super().__init__(address, handler)


class _ProbeHTTPHandler(BaseHTTPRequestHandler):
    """Serve only the connectivity path on the router's LAN address."""

    def _respond(self) -> None:
        if urlsplit(self.path).path not in PROBE_PATHS or not self.server.probe.active:
            self.send_error(404)
            return
        self.send_response(204)
        self.send_header("Content-Length", "0")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()

    def do_GET(self) -> None:  # noqa: N802
        self._respond()

    def do_HEAD(self) -> None:  # noqa: N802
        self._respond()

    def log_message(self, format: str, *args: Any) -> None:
        log.debug("bootstrap probe HTTP: " + format, *args)


def _lan_ipv4_address(iface: str, run_cmd: RunCmd) -> str | None:
    """Return a global IPv4 address, the destination used by iptables REDIRECT."""
    try:
        proc = run_cmd(["ip", "-j", "-4", "addr", "show", "dev", iface], check=False)
        devices = json.loads(getattr(proc, "stdout", "") or "[]")
    except (OSError, net.NetError, json.JSONDecodeError, TypeError):
        return None
    for device in devices:
        for address in device.get("addr_info", []):
            local = address.get("local")
            if address.get("family") != "inet" or address.get("scope") != "global":
                continue
            if not isinstance(local, str):
                continue
            try:
                if not ipaddress.ip_address(local).is_loopback:
                    return local
            except ValueError:
                continue
    return None


def _default_run(args: list[str], *, check: bool = False) -> Any:
    return net.run_or_dry(args, check=check)


def _remove_probe_chain(run_cmd: RunCmd) -> None:
    """Remove the ZIPPIE_PROBE nat/PREROUTING jump and chain (bounded)."""
    for _ in range(8):
        proc = run_cmd(
            ["iptables", "-t", "nat", "-D", "PREROUTING", "-j", PROBE_CHAIN], check=False
        )
        if getattr(proc, "returncode", 1) != 0:
            break
    run_cmd(["iptables", "-t", "nat", "-F", PROBE_CHAIN], check=False)
    run_cmd(["iptables", "-t", "nat", "-X", PROBE_CHAIN], check=False)


def _reload_dnsmasq(dnsmasq_service: str, run_cmd: RunCmd) -> None:
    if not dnsmasq_service:
        return
    try:
        run_cmd([dnsmasq_service, "reload"], check=False)
    except (OSError, net.NetError) as exc:
        log.warning("bootstrap probe: dnsmasq reload failed: %s", exc)


def clear_probe_artifacts(
    *,
    dnsmasq_dir: Path = DEFAULT_DNSMASQ_DIR,
    dnsmasq_service: str = DEFAULT_DNSMASQ_SERVICE,
    run_cmd: RunCmd = _default_run,
) -> None:
    """Remove any leftover dnsmasq drop-in and iptables redirect chain.

    Safe to call on shutdown or `zippie down` even when never armed.
    """
    dropin = dnsmasq_dir / DROPIN_FILENAME
    removed_file = False
    try:
        if dropin.exists():
            dropin.unlink()
            removed_file = True
    except OSError as exc:
        log.warning("bootstrap probe: could not remove %s: %s", dropin, exc)

    try:
        _remove_probe_chain(run_cmd)
    except (OSError, net.NetError) as exc:
        log.warning("bootstrap probe: could not clear %s chain: %s", PROBE_CHAIN, exc)

    if removed_file:
        _reload_dnsmasq(dnsmasq_service, run_cmd)


class BootstrapConnectivityProbe:
    """Edge-triggered controller for the local Android HTTP 204 bootstrap probe."""

    def __init__(
        self,
        *,
        enabled: bool = True,
        console_port: int = 8787,
        probe_host: str = DEFAULT_PROBE_HOST,
        probe_ip: str = DEFAULT_PROBE_IP,
        lan_iface: str = LAN_IFACE,
        dnsmasq_dir: Path = DEFAULT_DNSMASQ_DIR,
        dnsmasq_service: str = DEFAULT_DNSMASQ_SERVICE,
        run_cmd: RunCmd = _default_run,
        lan_address: str | None = None,
        console_host: str = "127.0.0.1",
    ) -> None:
        self.enabled = enabled
        self.console_port = console_port
        self.probe_host = probe_host
        self.probe_ip = probe_ip
        self.lan_iface = lan_iface
        self.dnsmasq_dir = dnsmasq_dir
        self.dnsmasq_service = dnsmasq_service
        self._run_cmd = run_cmd
        self.lan_address = lan_address
        self.console_host = console_host
        self._active = False
        self._http_server: _ProbeHTTPServer | None = None
        self._http_thread: threading.Thread | None = None

    @property
    def active(self) -> bool:
        return self._active

    def sync(self, *, any_leg_carrying: bool) -> bool:
        """Align probe responder state with whether any leg is carrying.

        Returns True when the armed state changed, False on steady-state ticks.
        """
        want = self.enabled and not any_leg_carrying
        if want == self._active:
            return False
        if want:
            self._arm()
            return self._active
        else:
            self.disarm()
        return True

    def _arm(self) -> None:
        host = self.lan_address or _lan_ipv4_address(self.lan_iface, self._run_cmd)
        if host is None:
            log.warning("bootstrap probe: no global IPv4 address on %s; not arming", self.lan_iface)
            return
        if not self.dnsmasq_dir.is_dir():
            log.warning("bootstrap probe: %s is absent; not arming", self.dnsmasq_dir)
            return
        if self.console_host not in (_EVERY_ADDRESS, host) and not self._start_http_server(host):
            return

        dropin = self.dnsmasq_dir / DROPIN_FILENAME
        content = (
            "# Managed by zippie bootstrap probe; removed once a leg carries.\n"
            f"address=/{self.probe_host}/{self.probe_ip}\n"
        )
        try:
            dropin.write_text(content, encoding="utf-8")
        except OSError as exc:
            self._stop_http_server()
            log.warning("bootstrap probe: could not write %s: %s", dropin, exc)
            return

        try:
            self._install_redirect()
        except (OSError, net.NetError) as exc:
            self._stop_http_server()
            try:
                dropin.unlink()
            except OSError as remove_exc:
                log.warning(
                    "bootstrap probe: could not remove %s after redirect failure: %s",
                    dropin,
                    remove_exc,
                )
            log.warning("bootstrap probe: could not install iptables redirect: %s", exc)
            return

        _reload_dnsmasq(self.dnsmasq_service, self._run_cmd)

        self._active = True
        log.info(
            "bootstrap probe armed: %s -> %s -> :%d (no leg carrying)",
            self.probe_host,
            self.probe_ip,
            self.console_port,
        )

    def _start_http_server(self, host: str) -> bool:
        """Listen on the LAN address, for a console that does not.

        A console that does listen there holds the port, and answers the probe
        paths itself while this probe is active.
        """
        try:
            server = _ProbeHTTPServer((host, self.console_port), _ProbeHTTPHandler, self)
        except OSError as exc:
            log.warning(
                "bootstrap probe: cannot bind LAN responder on %s:%d: %s",
                host,
                self.console_port,
                exc,
            )
            return False
        thread = threading.Thread(
            target=server.serve_forever,
            name="zippie-bootstrap-probe",
            daemon=True,
        )
        thread.start()
        self._http_server = server
        self._http_thread = thread
        return True

    def _install_redirect(self) -> None:
        self._run_cmd(["iptables", "-t", "nat", "-N", PROBE_CHAIN], check=False)
        self._run_cmd(["iptables", "-t", "nat", "-F", PROBE_CHAIN], check=False)
        check = self._run_cmd(
            ["iptables", "-t", "nat", "-C", "PREROUTING", "-j", PROBE_CHAIN],
            check=False,
        )
        if getattr(check, "returncode", 1) != 0:
            self._run_cmd(
                ["iptables", "-t", "nat", "-I", "PREROUTING", "1", "-j", PROBE_CHAIN],
                check=False,
            )
        self._run_cmd(
            [
                "iptables",
                "-t",
                "nat",
                "-A",
                PROBE_CHAIN,
                "-i",
                self.lan_iface,
                "-d",
                f"{self.probe_ip}/32",
                "-p",
                "tcp",
                "--dport",
                "80",
                "-j",
                "REDIRECT",
                "--to-ports",
                str(self.console_port),
            ],
            check=False,
        )

    def disarm(self) -> None:
        """Remove local probe interception and stop answering 204."""
        was_active = self._active
        self._active = False
        self._stop_http_server()
        clear_probe_artifacts(
            dnsmasq_dir=self.dnsmasq_dir,
            dnsmasq_service=self.dnsmasq_service,
            run_cmd=self._run_cmd,
        )
        if was_active:
            log.info("bootstrap probe disarmed")

    def _stop_http_server(self) -> None:
        server, self._http_server = self._http_server, None
        thread, self._http_thread = self._http_thread, None
        if server is not None:
            server.shutdown()
            server.server_close()
        if thread is not None:
            thread.join(timeout=2)
