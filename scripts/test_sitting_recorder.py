"""Tests for scripts/sitting-recorder.py (quadseven/zippie#699).

Feeds the repo's real golden router document
(`travel/bond-agent/tests/fixtures/status_document_golden.json`) and real
`hub.Registry.snapshot()` into the recorder (never invented shapes), and tests
closed-list scrubbing, stable leg IDs, missing-field reporting, HTTPException
handling, saved router/hub URL config, router candidate fallback, sleep-gap
accounting, good/odd/good mid-drive resilience, and bare env -i recording.
"""

from __future__ import annotations

import http.client
import http.server
import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parents[1]
SCRIPT = REPO / "scripts/sitting-recorder.py"
GOLDEN = REPO / "travel/bond-agent/tests/fixtures/status_document_golden.json"
sys.path.insert(0, str(REPO / "hub"))


def _load_module():
    spec = importlib.util.spec_from_file_location("sitting_recorder", SCRIPT)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules["sitting_recorder"] = mod
    spec.loader.exec_module(mod)
    return mod


class SittingRecorderRealShapeTests(unittest.TestCase):
    def setUp(self):
        self.mod = _load_module()

    def test_real_golden_router_doc_and_real_hub_snapshot_preserve_all_fields(self):
        """Feed real status_document_golden.json and real hub.Registry.snapshot()."""
        import hub as hub_mod

        router_doc = json.loads(GOLDEN.read_text(encoding="utf-8"))
        router_doc["transport"] = {"takeovers": 2, "sent_first": 11}
        router_doc["withdrawn_legs"] = [
            {
                "name": "sample-phone-alpha",
                "leg_report": {"v": 1, "state": "paused", "reason": "budget_spent"},
            }
        ]
        router_doc["idle_phones"] = [{"name": "sample-phone-alpha", "age_s": 12.5}]

        reg = hub_mod.Registry(
            [{"name": "router-alpha", "label": "Travel Router Alpha"}]
        )
        reg.note_router("router-alpha", router_doc, reachable=True)
        hub_doc = {"nodes": reg.snapshot()}

        legs = self.mod.IdTable("leg")
        nodes = self.mod.IdTable("node")
        r_proj = self.mod.project_router_status(router_doc, legs)
        h_proj = self.mod.project_hub_nodes(hub_doc, nodes, legs)
        combined = json.dumps({"r": r_proj, "h": h_proj})

        for forbidden in ("router-alpha", "Travel Router Alpha", "sample-phone-alpha"):
            self.assertNotIn(forbidden, combined)
        if router_doc.get("home_ip"):
            self.assertNotIn(str(router_doc["home_ip"]), combined)
        self.assertNotIn("home_ip", r_proj)

        self.assertEqual(self.mod.missing_router_fields(router_doc), [])
        self.assertIn("datapath_engine", r_proj)
        self.assertIn("uptime_s", r_proj)
        self.assertEqual(r_proj["transport"], {"takeovers": 2, "sent_first": 11})
        self.assertEqual(len(r_proj["paths"]), len(router_doc["paths"]))
        p0 = r_proj["paths"][0]
        for key in (
            "leg",
            "cost_class",
            "activity",
            "state",
            "contributing",
            "in_bond",
            "never_handshaked",
            "shed_for_latency",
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
            "on_probation",
            "no_reply_elapsed_s",
        ):
            self.assertIn(key, p0, f"missing {key} in projected golden path")
        self.assertEqual(
            r_proj["withdrawn_legs"][0]["leg_report"],
            {"state": "paused", "reason": "budget_spent"},
        )
        self.assertEqual(r_proj["idle_phones"][0]["age_s"], 12.5)
        self.assertNotIn('"other"', json.dumps(r_proj))

        self.assertEqual(self.mod.missing_hub_fields(hub_doc), [])
        node = h_proj["nodes"][0]
        self.assertEqual(node["node"], "node-1")
        for key in ("bond", "carrying", "staleMs", "unreachable", "legs"):
            self.assertIn(key, node, f"missing {key} in projected hub node")

    def test_allowlists_cover_all_real_models_enums_and_non_list_paths_flagged(self):
        sys.path.insert(0, str(REPO / "travel/bond-agent"))
        from zippie.models import BondMode, CostClass, Datapath, PathState

        for cc in CostClass:
            self.assertIn(cc.value, self.mod.SAFE_KINDS)
        for bm in BondMode:
            self.assertIn(bm.value, self.mod.SAFE_STATES)
        for dp in Datapath:
            self.assertIn(dp.value, self.mod.SAFE_STATES)
        for ps in PathState:
            self.assertIn(ps.value, self.mod.SAFE_STATES)
        for rs in (
            "out",
            "bypassed",
            "silent",
            "heartbeat_only",
            "on_wifi_relay_stopped",
        ):
            self.assertIn(rs, self.mod.SAFE_STATES)
        miss = self.mod.missing_router_fields(
            {
                "build": {},
                "datapath_engine": "go",
                "uptime_s": 1,
                "metered_while_free": [],
                "transport": {},
                "paths": "broken",
            }
        )
        self.assertIn("paths(not-list)", miss)

    def test_closed_allowlist_replaces_hostile_leg_report_and_unknown_enums_with_other(
        self,
    ):
        legs = self.mod.IdTable("leg")
        for hostile in ("192.0.2.7", "my-host.example", "owner-phone-15"):
            rec = self.mod.project_router_status(
                {
                    "paths": [
                        {
                            "name": "p1",
                            "cost_class": "weird-cost",
                            "activity": "weird-act",
                            "state": "weird-state",
                            "relay_state": "weird-relay",
                            "withdraw_reason": hostile,
                            "leg_report": {"state": hostile, "reason": hostile},
                        }
                    ]
                },
                legs,
            )
            p = rec["paths"][0]
            self.assertEqual(p["cost_class"], "other")
            self.assertEqual(p["activity"], "other")
            self.assertEqual(p["state"], "other")
            self.assertEqual(p["relay_state"], "other")
            self.assertEqual(p["withdraw_reason"], "other")
            self.assertEqual(p["leg_report"], {"state": "other", "reason": "other"})
            self.assertNotIn(hostile, json.dumps(rec))

    def test_leg_keeps_stable_id_across_drop_and_return(self):
        legs = self.mod.IdTable("leg")
        s1 = self.mod.project_router_status(
            {
                "paths": [
                    {"name": "eth0", "rx_bytes": 10},
                    {"name": "relay-a", "rx_bytes": 20},
                ]
            },
            legs,
        )
        s2 = self.mod.project_router_status(
            {"paths": [{"name": "eth0", "rx_bytes": 30}]}, legs
        )
        s3 = self.mod.project_router_status(
            {
                "paths": [
                    {"name": "eth0", "rx_bytes": 40},
                    {"name": "relay-b", "rx_bytes": 5},
                    {"name": "relay-a", "rx_bytes": 99},
                ]
            },
            legs,
        )
        self.assertEqual([p["leg"] for p in s1["paths"]], ["leg-1", "leg-2"])
        self.assertEqual([p["leg"] for p in s2["paths"]], ["leg-1"])
        self.assertEqual([p["leg"] for p in s3["paths"]], ["leg-1", "leg-3", "leg-2"])

    def test_http_exception_incomplete_read_is_caught_not_crash(self):
        with mock.patch.object(
            self.mod, "urlopen", side_effect=http.client.IncompleteRead(b"part", 10)
        ):
            data, err = self.mod.fetch_json("http://127.0.0.1:8787/api/status")
        self.assertIsNone(data)
        self.assertEqual(err, "IncompleteRead")

    def test_resolve_urls_from_saved_config_outside_repo(self):
        with tempfile.TemporaryDirectory() as td:
            conf = Path(td) / ".config/zippie/sitting-recorder.conf"
            conf.parent.mkdir(parents=True)
            conf.write_text(
                "router_url=http://192.0.2.1:8787/api/status,http://192.0.2.8:8787/api/status\n"
                "hub_url=https://hub.example/api/nodes\n",
                encoding="utf-8",
            )
            with mock.patch.dict(os.environ, {}, clear=True):
                got_r = self.mod.resolve_router_urls("", home=Path(td))
                got_h = self.mod.resolve_hub_url("", home=Path(td))
            self.assertEqual(
                got_r,
                (
                    "http://192.0.2.1:8787/api/status",
                    "http://192.0.2.8:8787/api/status",
                ),
            )
            self.assertEqual(got_h, "https://hub.example/api/nodes")

    def test_pick_router_url_falls_back_to_second_candidate(self):
        candidates = (
            "http://192.0.2.1:8787/api/status",
            "http://192.0.2.8:8787/api/status",
        )

        def fake_fetch(url, timeout=5.0):
            if "192.0.2.1" in url:
                return None, "URLError"
            return {"build": {"commit": "bb499e02"}, "paths": []}, None

        with mock.patch.object(self.mod, "fetch_json", side_effect=fake_fetch):
            chosen, data, err = self.mod.pick_router_url(candidates)
        self.assertEqual(chosen, "http://192.0.2.8:8787/api/status")
        self.assertIsNotNone(data)
        self.assertIsNone(err)

    def test_sleep_gap_detection_and_url_scheme_refusal(self):
        self.assertAlmostEqual(
            self.mod.detect_sleep_gap(65.0, 5.0, 5.0), 60.0, places=1
        )
        self.assertEqual(self.mod.detect_sleep_gap(5.1, 5.0, 5.0), 0.0)
        self.assertEqual(
            self.mod.main(
                [
                    "--router-url",
                    "file:///etc/passwd",
                    "--duration",
                    "1",
                    "--no-caffeinate",
                ]
            ),
            2,
        )


class SittingRecorderLoopbackTests(unittest.TestCase):
    def test_bare_env_loopback_reports_missing_fields_once_and_hub_not_read(self):
        """Real script under bare env -i: reports missing_fields once, prints HUB NOT READ."""
        calls = {"n": 0}

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, format, *args):
                return

            def do_GET(self):
                calls["n"] += 1
                body = json.dumps(
                    {
                        "build": {"commit": "bb499e02", "fingerprint": "abcd1234"},
                        "paths": [{"name": "eth0", "rx_bytes": 100 * calls["n"]}],
                    }
                ).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        port = server.server_address[1]
        t = threading.Thread(target=server.serve_forever, daemon=True)
        t.start()
        try:
            with tempfile.TemporaryDirectory() as td:
                out_file = Path(td) / "sitting.txt"
                env = {
                    "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
                    "HOME": td,
                    "ZIPPIE_ROUTER_STATUS_URL": f"http://127.0.0.1:{port}/api/status",
                }
                proc = subprocess.run(
                    [
                        sys.executable,
                        "-I",
                        str(SCRIPT),
                        "--out",
                        str(out_file),
                        "--interval",
                        "0.1",
                        "--progress-every",
                        "0.15",
                        "--duration",
                        "0.35",
                        "--no-caffeinate",
                    ],
                    env=env,
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    text=True,
                    timeout=15,
                    check=False,
                )
                self.assertEqual(proc.returncode, 0, proc.stderr)
                self.assertIn("HUB NOT READ", proc.stdout)
                self.assertIn("warning: router missing expected fields:", proc.stdout)
                records = [
                    json.loads(line)
                    for line in out_file.read_text(encoding="utf-8").splitlines()
                    if line.strip()
                ]
                missing_recs = [r for r in records if r["type"] == "missing_fields"]
                self.assertEqual(len(missing_recs), 1)
                self.assertIn("transport", missing_recs[0]["missing"])
        finally:
            server.shutdown()
            server.server_close()

    def test_good_odd_good_pages_keep_recording_and_log_could_not_read(self):
        """Good page, odd page (paths not a list), good page -> keeps recording."""
        mod = _load_module()
        golden = json.loads(GOLDEN.read_text(encoding="utf-8"))
        golden["transport"] = {"takeovers": 0, "sent_first": 0}
        odd = dict(golden, paths="not-a-list")
        seq = iter([(golden, None), (odd, None), (golden, None)])
        calls = {"n": 0}

        def fake_fetch(_url, timeout=5.0):
            calls["n"] += 1
            return next(seq)

        stop_flag = [False]

        def fake_sleep(_s):
            if calls["n"] >= 3:
                stop_flag[0] = True

        with tempfile.TemporaryDirectory() as td:
            out_file = Path(td) / "good-odd-good.txt"
            cfg = mod.RunConfig(
                router_urls=("http://127.0.0.1:8787/api/status",),
                hub_url="",
                out_path=out_file,
                interval=0.01,
                hub_interval=60.0,
                progress_every=60.0,
                duration=0.0,
            )
            with (
                mock.patch.object(mod, "fetch_json", side_effect=fake_fetch),
                mock.patch.object(mod.time, "sleep", side_effect=fake_sleep),
            ):
                lines_written, _ = mod.run_loop(cfg, stop_flag)

            records = [
                json.loads(line)
                for line in out_file.read_text(encoding="utf-8").splitlines()
                if line.strip()
            ]
            self.assertEqual(lines_written, 3)
            self.assertEqual(
                [r["type"] for r in records], ["router", "error", "router"]
            )
            self.assertEqual(records[1]["error"], "could not read this answer")


if __name__ == "__main__":
    unittest.main()
