"""Tests for the Android Wi-Fi cold-start association diagnostic (#18).

Distinguishes the two cold-start failure mechanisms from captured Android
`dumpsys wifi` and `dumpsys connectivity` output:
  - REFUSED_AFTER_VALIDATION: handset scanned/saw the SSID and rejected or
    temporarily disabled it for NO_INTERNET after validation probes failed.
  - NEVER_SCANNED: handset has the saved SSID enabled, Wi-Fi is on, and the
    SSID is absent from recent scan results (scan suppression / Doze).
  - ASSOCIATED_PARTIAL_OR_UNVALIDATED: handset is associated to the target SSID
    with PARTIAL_CONNECTIVITY or without VALIDATED (expected bootstrap state).
  - ASSOCIATED_VALIDATED: handset is associated and validated (healthy).
  - INCONCLUSIVE: insufficient evidence in the dumpsys capture.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

from zippie.wifi_assoc_diag import AssocVerdict, diagnose_wifi_association

SSID = "travel-router"

DUMP_REFUSED_NO_INTERNET = f"""
Wi-Fi is enabled
mWifiInfo SSID: <unknown ssid>, BSSID: <none>, Supplicant state: DISCONNECTED
Latest scan results:
    BSSID              Frequency  RSSI    Age(sec)     SSID
  <bssid-router>          5180   -42       4.2        {SSID}
Configured networks:
ID: 0 SSID: "{SSID}" PROVIDER-NAME: null BSSID: null FQDN: null PRIO: 0 HIDDEN: false
NetworkSelectionStatus NETWORK_SELECTION_TEMPORARY_DISABLED
NETWORK_SELECTION_DISABLE_REASON: NETWORK_SELECTION_DISABLED_NO_INTERNET_TEMPORARY
hasEverConnected: true
hasEverValidatedInternetAccess: true
"""

DUMP_CONNECTIVITY_FAILED_PROBE = """
NetworkAgentInfo [WIFI () - 104]
  Capabilities: [ Transports: WIFI Capabilities: NOT_METERED&INTERNET&NOT_RESTRICTED ]
  Validation logs (most recent first):
    10:01:12.100 - PROBE_DNS connectivitycheck.gstatic.com 50ms FAIL
    10:01:12.120 - PROBE_DNS www.google.com 50ms FAIL
    10:01:12.130 - NETWORK_VALIDATION_RESULT_INVALID
"""

DUMP_NEVER_SCANNED = f"""
Wi-Fi is enabled
mWifiInfo SSID: <unknown ssid>, BSSID: <none>, Supplicant state: DISCONNECTED
Latest scan results:
    BSSID              Frequency  RSSI    Age(sec)     SSID
  <bssid-other>           2412   -70      12.0        neighbor-net
Configured networks:
ID: 0 SSID: "{SSID}" PROVIDER-NAME: null BSSID: null FQDN: null PRIO: 0 HIDDEN: false
NetworkSelectionStatus NETWORK_SELECTION_ENABLED
hasEverConnected: true
hasEverValidatedInternetAccess: true
"""

DUMP_ASSOCIATED_PARTIAL = f"""
Wi-Fi is enabled
mWifiInfo SSID: "{SSID}", BSSID: <bssid-router>, Supplicant state: COMPLETED
Latest scan results:
  <bssid-router>          5180   -38       2.1        {SSID}
Configured networks:
ID: 0 SSID: "{SSID}"
NetworkSelectionStatus NETWORK_SELECTION_ENABLED
"""

DUMP_CONNECTIVITY_PARTIAL = """
NetworkAgentInfo [WIFI () - 108]
  Capabilities: [ Transports: WIFI Capabilities: NOT_METERED&INTERNET&PARTIAL_CONNECTIVITY ]
  Validation logs (most recent first):
    10:02:01.100 - PROBE_HTTP http://connectivitycheck.gstatic.com/generate_204 8ms OK 204
    10:02:01.300 - PROBE_HTTPS https://www.google.com/generate_204 200ms FAIL
    10:02:01.310 - NETWORK_VALIDATION_RESULT_PARTIAL
"""

DUMP_CONNECTIVITY_VALIDATED = """
NetworkAgentInfo [WIFI () - 110]
  Capabilities: [ Transports: WIFI Capabilities: NOT_METERED&INTERNET&VALIDATED ]
  Validation logs (most recent first):
    10:03:01.100 - PROBE_HTTP http://connectivitycheck.gstatic.com/generate_204 22ms OK 204
    10:03:01.150 - PROBE_HTTPS https://www.google.com/generate_204 45ms OK 204
    10:03:01.160 - NETWORK_VALIDATION_RESULT_VALID
"""


def test_classifies_refused_after_validation():
    result = diagnose_wifi_association(
        wifi_dump=DUMP_REFUSED_NO_INTERNET,
        connectivity_dump=DUMP_CONNECTIVITY_FAILED_PROBE,
        ssid=SSID,
    )
    assert result.verdict == AssocVerdict.REFUSED_AFTER_VALIDATION
    assert result.ssid_in_scan is True
    assert result.no_internet_disabled is True
    assert "bootstrap" in result.recommended_fix.lower()


def test_classifies_never_scanned():
    result = diagnose_wifi_association(
        wifi_dump=DUMP_NEVER_SCANNED,
        connectivity_dump="",
        ssid=SSID,
    )
    assert result.verdict == AssocVerdict.NEVER_SCANNED
    assert result.ssid_configured is True
    assert result.ssid_in_scan is False
    assert result.no_internet_disabled is False
    assert "internet" in result.recommended_fix.lower()


def test_classifies_associated_partial_connectivity():
    result = diagnose_wifi_association(
        wifi_dump=DUMP_ASSOCIATED_PARTIAL,
        connectivity_dump=DUMP_CONNECTIVITY_PARTIAL,
        ssid=SSID,
    )
    assert result.verdict == AssocVerdict.ASSOCIATED_PARTIAL_OR_UNVALIDATED
    assert result.associated is True
    assert result.partial_connectivity is True
    assert result.validated is False


def test_classifies_associated_validated():
    result = diagnose_wifi_association(
        wifi_dump=DUMP_ASSOCIATED_PARTIAL,
        connectivity_dump=DUMP_CONNECTIVITY_VALIDATED,
        ssid=SSID,
    )
    assert result.verdict == AssocVerdict.ASSOCIATED_VALIDATED
    assert result.associated is True
    assert result.validated is True


def test_classifies_empty_dump_as_inconclusive():
    result = diagnose_wifi_association(wifi_dump="", connectivity_dump="", ssid=SSID)
    assert result.verdict == AssocVerdict.INCONCLUSIVE


def test_cli_outputs_json_verdict(tmp_path: Path):
    wifi_file = tmp_path / "wifi.txt"
    conn_file = tmp_path / "conn.txt"
    wifi_file.write_text(DUMP_REFUSED_NO_INTERNET, encoding="utf-8")
    conn_file.write_text(DUMP_CONNECTIVITY_FAILED_PROBE, encoding="utf-8")

    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "zippie.wifi_assoc_diag",
            "--ssid",
            SSID,
            "--wifi-dump",
            str(wifi_file),
            "--connectivity-dump",
            str(conn_file),
            "--json",
        ],
        cwd=Path(__file__).resolve().parents[1],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    payload = json.loads(proc.stdout)
    assert payload["verdict"] == AssocVerdict.REFUSED_AFTER_VALIDATION.value
    assert payload["ssid"] == SSID
    assert payload["no_internet_disabled"] is True
