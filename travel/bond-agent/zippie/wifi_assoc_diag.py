"""Software-level diagnostic for Android Wi-Fi association on no-WAN cold start (#18).

Parses captured `adb shell dumpsys wifi` and `adb shell dumpsys connectivity`
output to distinguish the two failure paths:

  - REFUSED_AFTER_VALIDATION: the handset scanned the SSID and disabled or
    rejected it after HTTP/HTTPS connectivity probes failed (NO_INTERNET).
    Fix: router-side local HTTP 204 bootstrap probe (`bootstrap_connectivity_probe`).
  - NEVER_SCANNED: the handset has Wi-Fi enabled and the SSID configured with
    NETWORK_SELECTION_ENABLED, and a captured scan-results section omits it.
    Fix: companion-side NetworkRequest for TRANSPORT_WIFI without
    NET_CAPABILITY_INTERNET while the relay is armed.
  - ASSOCIATED_PARTIAL_OR_UNVALIDATED: the handset is associated to the target
    SSID with PARTIAL_CONNECTIVITY or unvalidated status (expected bootstrap
    state while waiting for the cellular leg to form the bond).
  - ASSOCIATED_VALIDATED: the handset is associated and validated (healthy).
  - INCONCLUSIVE: the capture lacks enough evidence to distinguish the paths.

Usage:
    python3 -m zippie.wifi_assoc_diag --ssid <ssid> \\
        --wifi-dump wifi.txt [--connectivity-dump conn.txt] [--json]
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from dataclasses import asdict, dataclass
from enum import Enum
from pathlib import Path


class AssocVerdict(str, Enum):
    REFUSED_AFTER_VALIDATION = "REFUSED_AFTER_VALIDATION"
    NEVER_SCANNED = "NEVER_SCANNED"
    ASSOCIATED_PARTIAL_OR_UNVALIDATED = "ASSOCIATED_PARTIAL_OR_UNVALIDATED"
    ASSOCIATED_VALIDATED = "ASSOCIATED_VALIDATED"
    INCONCLUSIVE = "INCONCLUSIVE"


@dataclass(frozen=True)
class AssocDiagnosis:
    ssid: str
    verdict: AssocVerdict
    wifi_enabled: bool
    associated: bool
    ssid_configured: bool
    ssid_in_scan: bool
    no_internet_disabled: bool
    validation_failed: bool
    partial_connectivity: bool
    validated: bool
    recommended_fix: str
    evidence: tuple[str, ...]

    def to_dict(self) -> dict[str, object]:
        data = asdict(self)
        data["verdict"] = self.verdict.value
        data["evidence"] = list(self.evidence)
        return data


def _extract_section(text: str, start_pattern: str, stop_patterns: tuple[str, ...]) -> str:
    match = re.search(start_pattern, text, re.IGNORECASE | re.MULTILINE)
    if not match:
        return ""
    rest = text[match.end() :]
    end = len(rest)
    for pat in stop_patterns:
        stop = re.search(pat, rest, re.IGNORECASE | re.MULTILINE)
        if stop and stop.start() < end:
            end = stop.start()
    return rest[:end]


def _extract_configured_block(wifi_dump: str, ssid: str) -> str:
    escaped = re.escape(ssid)
    pattern = re.compile(rf'ID:\s*\d+\s+SSID:\s*"{escaped}"', re.MULTILINE)
    match = pattern.search(wifi_dump)
    if not match:
        return ""
    rest = wifi_dump[match.start() :]
    next_id = re.search(r"\nID:\s*\d+\s+SSID:", rest[1:])
    if next_id:
        return rest[: next_id.start() + 1]
    return rest[:2000]


def _classify_verdict(
    *,
    wifi_enabled: bool,
    associated: bool,
    ssid_configured: bool,
    ssid_in_scan: bool,
    scan_results_present: bool,
    no_internet_disabled: bool,
    validation_failed: bool,
    validated: bool,
) -> tuple[AssocVerdict, str]:
    if associated and validated:
        return (
            AssocVerdict.ASSOCIATED_VALIDATED,
            "Healthy: handset is associated and validated on the router Wi-Fi.",
        )
    if associated:
        return (
            AssocVerdict.ASSOCIATED_PARTIAL_OR_UNVALIDATED,
            "Expected bootstrap state: handset is associated without full validation. "
            "Verify Wi-Fi-pinned console/announce sockets (D23) if no leg appears.",
        )
    if no_internet_disabled or (ssid_in_scan and validation_failed):
        return (
            AssocVerdict.REFUSED_AFTER_VALIDATION,
            "Enable router-side local HTTP 204 bootstrap connectivity probe "
            "(policy.bootstrap_connectivity_probe = true) while no leg is carrying.",
        )
    if scan_results_present and ssid_configured and wifi_enabled and not ssid_in_scan:
        return (
            AssocVerdict.NEVER_SCANNED,
            "Handset never scanned the saved SSID. Request router Wi-Fi from the companion "
            "with TRANSPORT_WIFI and without NET_CAPABILITY_INTERNET while the relay is armed.",
        )
    return (
        AssocVerdict.INCONCLUSIVE,
        "Capture full `adb shell dumpsys wifi` and `adb shell dumpsys connectivity` "
        "output while the router has no WAN uplink and re-run this diagnostic.",
    )


def diagnose_wifi_association(
    *,
    wifi_dump: str,
    connectivity_dump: str,
    ssid: str,
) -> AssocDiagnosis:
    """Classify Android cold-start Wi-Fi state from dumpsys captures."""
    escaped_ssid = re.escape(ssid)
    scan_section = _extract_section(
        wifi_dump,
        r"Latest scan results:",
        (r"^Configured networks:", r"^mWifiConfigManager", r"^InternalScoreCurves"),
    )
    config_block = _extract_configured_block(wifi_dump, ssid)

    wifi_enabled = bool(re.search(r"Wi-Fi is enabled", wifi_dump, re.IGNORECASE))
    associated = bool(
        re.search(
            rf'mWifiInfo[^\n]*SSID:\s*"?{escaped_ssid}"?[^\n]*Supplicant state:\s*COMPLETED',
            wifi_dump,
            re.IGNORECASE,
        )
    )
    ssid_in_scan = bool(
        scan_section and re.search(rf'(?:^|\s|"){escaped_ssid}(?:\s|"|$)', scan_section, re.M)
    )
    ssid_configured = bool(config_block)
    no_internet_disabled = bool(
        re.search(
            r"DISABLED_NO_INTERNET_(?:TEMPORARY|PERMANENT)|NETWORK_SELECTION_(?:TEMPORARY|PERMANENTLY)_DISABLED[^\n]*NO_INTERNET",
            config_block or wifi_dump,
            re.IGNORECASE,
        )
    )
    validation_failed = bool(
        re.search(r"NETWORK_VALIDATION_RESULT_INVALID", connectivity_dump, re.IGNORECASE)
    )
    partial_connectivity = bool(
        re.search(
            r"PARTIAL_CONNECTIVITY|NETWORK_VALIDATION_RESULT_PARTIAL",
            connectivity_dump,
            re.IGNORECASE,
        )
    )
    validated = bool(
        re.search(
            r"\bVALIDATED\b|NETWORK_VALIDATION_RESULT_VALID\b",
            connectivity_dump,
            re.IGNORECASE,
        )
    )

    evidence = tuple(
        msg
        for cond, msg in (
            (wifi_enabled, "Wi-Fi is enabled"),
            (associated, f'mWifiInfo reports COMPLETED association on "{ssid}"'),
            (ssid_in_scan, f'Target SSID "{ssid}" appeared in Latest scan results'),
            (
                bool(scan_section) and not ssid_in_scan,
                f'Target SSID "{ssid}" absent from Latest scan results',
            ),
            (ssid_configured, f'Target SSID "{ssid}" is present in Configured networks'),
            (no_internet_disabled, "NetworkSelectionStatus shows DISABLED_NO_INTERNET"),
            (validation_failed, "ConnectivityService recorded NETWORK_VALIDATION_RESULT_INVALID"),
            (partial_connectivity, "ConnectivityService reports PARTIAL_CONNECTIVITY"),
            (validated, "ConnectivityService reports VALIDATED"),
        )
        if cond
    )
    verdict, fix = _classify_verdict(
        wifi_enabled=wifi_enabled,
        associated=associated,
        ssid_configured=ssid_configured,
        ssid_in_scan=ssid_in_scan,
        scan_results_present=bool(scan_section),
        no_internet_disabled=no_internet_disabled,
        validation_failed=validation_failed,
        validated=validated,
    )

    return AssocDiagnosis(
        ssid=ssid,
        verdict=verdict,
        wifi_enabled=wifi_enabled,
        associated=associated,
        ssid_configured=ssid_configured,
        ssid_in_scan=ssid_in_scan,
        no_internet_disabled=no_internet_disabled,
        validation_failed=validation_failed,
        partial_connectivity=partial_connectivity,
        validated=validated,
        recommended_fix=fix,
        evidence=evidence,
    )


def _read_optional(path: str | None) -> str:
    if not path:
        return ""
    if path == "-":
        return sys.stdin.read()
    return Path(path).read_text(encoding="utf-8", errors="replace")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Diagnose Android Wi-Fi association during a router no-WAN cold start."
    )
    parser.add_argument("--ssid", required=True, help="Target travel router Wi-Fi SSID.")
    parser.add_argument(
        "--wifi-dump",
        required=True,
        help="Path to `adb shell dumpsys wifi` output (or '-' for stdin).",
    )
    parser.add_argument(
        "--connectivity-dump",
        default=None,
        help="Optional path to `adb shell dumpsys connectivity` output.",
    )
    parser.add_argument("--json", action="store_true", help="Emit structured JSON output.")
    args = parser.parse_args(argv)

    diag = diagnose_wifi_association(
        wifi_dump=_read_optional(args.wifi_dump),
        connectivity_dump=_read_optional(args.connectivity_dump),
        ssid=args.ssid,
    )
    if args.json:
        print(json.dumps(diag.to_dict(), indent=2))
    else:
        print(f"verdict: {diag.verdict.value}")
        print(f"ssid: {diag.ssid}")
        print(f"recommended_fix: {diag.recommended_fix}")
        for line in diag.evidence:
            print(f"  - {line}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
