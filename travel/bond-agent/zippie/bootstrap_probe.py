"""Local Android HTTP connectivity-probe responder for no-WAN cold starts (#18).

When the travel router boots with no WAN uplink and no carrying leg yet, Android
handsets that previously validated this SSID probe:
  - HTTP:  http://connectivitycheck.gstatic.com/generate_204
  - HTTPS: https://www.google.com/generate_204

When both probes fail, Android marks the network NETWORK_VALIDATION_RESULT_INVALID,
tears down the unneeded Wi-Fi association, and disables auto-join with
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
spoofed), Android classifies the network as PARTIAL_CONNECTIVITY instead of
NO_INTERNET. Auto-join stays enabled, cellular remains the default network, and
the Wi-Fi-pinned companion app can announce its leg. The moment any leg carries,
all artifacts are removed and the console stops answering 204 so the next
Android re-probe upgrades cleanly to VALIDATED.

captive.apple.com is deliberately never overridden so lan-health.sh and
DiagnosticsMeasurer continue to measure real internet reachability.
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any, Callable

from zippie import net

log = logging.getLogger("zippie.bootstrap_probe")

DEFAULT_PROBE_HOST = "connectivitycheck.gstatic.com"
DEFAULT_PROBE_IP = "198.18.0.204"
# OpenWrt's dnsmasq init script configures conf-dir=/tmp/dnsmasq.d on tmpfs.
DEFAULT_DNSMASQ_DIR = Path("/tmp/dnsmasq.d")  # noqa: S108
DEFAULT_DNSMASQ_SERVICE = "/etc/init.d/dnsmasq"
DROPIN_FILENAME = "99-zippie-bootstrap-probe.conf"
PROBE_CHAIN = "ZIPPIE_PROBE"
LAN_IFACE = "br-lan"
PROBE_PATHS = frozenset({"/generate_204", "/gen_204"})

RunCmd = Callable[..., Any]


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
    ) -> None:
        self.enabled = enabled
        self.console_port = console_port
        self.probe_host = probe_host
        self.probe_ip = probe_ip
        self.lan_iface = lan_iface
        self.dnsmasq_dir = dnsmasq_dir
        self.dnsmasq_service = dnsmasq_service
        self._run_cmd = run_cmd
        self._active = False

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
        else:
            self.disarm()
        return True

    def _arm(self) -> None:
        dropin = self.dnsmasq_dir / DROPIN_FILENAME
        wrote_dns = False
        if self.dnsmasq_dir.is_dir():
            content = (
                "# Managed by zippie bootstrap probe; removed once a leg carries.\n"
                f"address=/{self.probe_host}/{self.probe_ip}\n"
            )
            try:
                dropin.write_text(content, encoding="utf-8")
                wrote_dns = True
            except OSError as exc:
                log.warning("bootstrap probe: could not write %s: %s", dropin, exc)
        else:
            log.debug("bootstrap probe: %s absent; skipping dnsmasq drop-in", self.dnsmasq_dir)

        try:
            self._install_redirect()
        except (OSError, net.NetError) as exc:
            log.warning("bootstrap probe: could not install iptables redirect: %s", exc)

        if wrote_dns:
            _reload_dnsmasq(self.dnsmasq_service, self._run_cmd)

        self._active = True
        log.info(
            "bootstrap probe armed: %s -> %s -> :%d (no leg carrying)",
            self.probe_host,
            self.probe_ip,
            self.console_port,
        )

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
        clear_probe_artifacts(
            dnsmasq_dir=self.dnsmasq_dir,
            dnsmasq_service=self.dnsmasq_service,
            run_cmd=self._run_cmd,
        )
        if was_active:
            log.info("bootstrap probe disarmed")
