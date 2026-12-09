"""End-to-end integration tests for pipeline, CLI, ThreadingHTTPServer API, and WAL fallback."""

from __future__ import annotations

import json
from pathlib import Path
import tempfile
import threading
import unittest
import urllib.error
import urllib.request

from skate_blade_ab.cli import main as cli_main
from skate_blade_ab.pipeline import SkateBladeAbEngine
from skate_blade_ab.server import create_server


class TestEndToEnd(unittest.TestCase):
    def test_unwritable_db_path_graceful_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            blocker_file = Path(tmpdir) / "blocker_file"
            blocker_file.write_text("occupied", encoding="utf-8")
            unwritable = blocker_file / "nested.sqlite"

            engine = SkateBladeAbEngine(db_path=unwritable, fallback_on_error=True)
            try:
                self.assertTrue(engine.store.degraded)
                self.assertEqual(engine.store.storage_mode, "memory_fallback")
                self.assertTrue(bool(engine.store.fallback_reason))
                demo_res = engine.run_demo()
                self.assertEqual(demo_res["assignment"]["total_requests"], 5)
                self.assertTrue(demo_res["ledger_verification"]["valid"])
            finally:
                engine.store.close()

    def test_breaker_trip_invalidates_caches_and_rolls_back(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            db_file = Path(tmpdir) / "e2e_wal.sqlite"
            engine = SkateBladeAbEngine(db_path=db_file)
            try:
                sample_reqs = json.loads(
                    (engine.project_root / "sample_data" / "blade_assign_requests.json").read_text(encoding="utf-8")
                )["requests"]
                assign_before = engine.assign_requests(sample_reqs)
                self.assertEqual(assign_before["total_requests"], 5)
                old_hash = assign_before["global_config_hash"]

                dirty_payload = json.loads(
                    (engine.project_root / "sample_data" / "edgebite_dirty_breaker.json").read_text(encoding="utf-8")
                )
                breaker_res = engine.evaluate_breaker_and_trip(
                    exp_key=dirty_payload["exp_key"],
                    expected_version=dirty_payload["expected_version"],
                    arm_observations=dirty_payload["arm_observations"],
                    auto_rollback=True,
                )
                self.assertEqual(breaker_res["tripped_count"], 1)
                self.assertIsNotNone(breaker_res["rollback_result"])
                new_hash = breaker_res["rollback_result"]["global_config_hash"]
                self.assertNotEqual(old_hash, new_hash)
                self.assertEqual(breaker_res["rollback_result"]["new_status"], "ROLLED_BACK")

                # Re-assign after rollback: exp_roh_ice_temp_v3 must route all requests to control arm
                assign_after = engine.assign_requests(sample_reqs)
                self.assertEqual(assign_after["global_config_hash"], new_hash)
                for dec in assign_after["decisions"]:
                    roh_layer = dec["effective_layers"].get("roh_hollow_layer")
                    if roh_layer is not None:
                        self.assertEqual(roh_layer["arm_id"], "ctrl_standard_roh")

                verify = engine.verify_ledger()
                self.assertTrue(verify["valid"])
                self.assertEqual(verify["status_code"], "LEDGER_CHAIN_VALID")
            finally:
                engine.store.close()

    def test_cli_demo_and_degraded_commands(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            db_demo = str(Path(tmpdir) / "cli_demo.sqlite")
            db_deg = str(Path(tmpdir) / "cli_deg.sqlite")
            rc_demo = cli_main(["--db-path", db_demo, "demo"])
            rc_deg = cli_main(["--db-path", db_deg, "degraded"])
            self.assertEqual(rc_demo, 0)
            self.assertEqual(rc_deg, 0)

            export_file = Path(tmpdir) / "cli_ledger.json"
            rc_exp = cli_main(["--db-path", db_deg, "ledger", "export", "--output", str(export_file)])
            self.assertEqual(rc_exp, 0)
            self.assertTrue(export_file.is_file())

    def test_cli_stale_version_conflict_returns_nonzero(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = str(Path(tmpdir) / "cli_lock.sqlite")
            rc_rb = cli_main(
                ["--db-path", db_path, "registry", "rollback", "--exp-key", "exp_roh_ice_temp_v3", "--expected-version", "99"]
            )
            self.assertEqual(rc_rb, 2)

    def test_http_server_routes_assign_breaker_and_stale_conflict(self) -> None:
        httpd = create_server(host="127.0.0.1", port=0, db_path=":memory:")
        port = httpd.server_address[1]
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        try:
            def _req(method: str, path: str, body: dict | None = None) -> tuple[int, dict]:
                data = json.dumps(body).encode("utf-8") if body is not None else None
                headers = {"Content-Type": "application/json"} if body is not None else {}
                req = urllib.request.Request(f"http://127.0.0.1:{port}{path}", data=data, headers=headers, method=method)
                try:
                    with urllib.request.urlopen(req, timeout=5) as resp:
                        return resp.status, json.loads(resp.read().decode("utf-8"))
                except urllib.error.HTTPError as err:
                    return err.code, json.loads(err.read().decode("utf-8"))

            s_health, health = _req("GET", "/healthz")
            self.assertEqual(s_health, 200)
            self.assertEqual(health["status"], "ok")

            s_routes, routes = _req("GET", "/routes")
            self.assertEqual(s_routes, 200)
            self.assertGreaterEqual(len(routes["routes"]), 10)

            s_assign, assigned = _req(
                "POST",
                "/api/assign",
                {
                    "requests": [
                        {
                            "request_id": "http-r1",
                            "skater_id": "sk_http_01",
                            "request_ts_utc": "2026-06-15T10:00:00Z",
                            "logits": [3.5, 1.0, -0.5],
                        }
                    ]
                },
            )
            self.assertEqual(s_assign, 200)
            self.assertEqual(assigned["matched_requests"], 1)

            s_srm, srm_res = _req(
                "POST",
                "/api/srm/probe",
                {
                    "exp_key": "exp_roh_ice_temp_v3",
                    "arm_counts": [
                        {"arm_id": "ctrl_standard_roh", "observed_count": 500, "expected_ratio": 0.5},
                        {"arm_id": "trt_adaptive_roh", "observed_count": 500, "expected_ratio": 0.5},
                    ],
                    "edge_readings_by_arm": {"ctrl_standard_roh": [1e5 + 0.01, 1e5 + 0.02, 1e5 + 0.015]},
                },
            )
            self.assertEqual(s_srm, 200)
            self.assertTrue(srm_res["overall_healthy"])

            # Stale expected_version returns HTTP 409 Conflict
            s_conflict, conflict_body = _req(
                "POST",
                "/api/experiments/rollback",
                {"exp_key": "exp_roh_ice_temp_v3", "expected_version": 99},
            )
            self.assertEqual(s_conflict, 409)
            self.assertEqual(conflict_body["error"], "STALE_VERSION_CONFLICT")

            s_verify, verify = _req("GET", "/api/ledger/verify")
            self.assertEqual(s_verify, 200)
            self.assertTrue(verify["valid"])
        finally:
            httpd.shutdown()
            httpd.server_close()
            httpd.engine.store.close()

    def test_http_eval_and_ledger_export_roundtrip(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            httpd = create_server(host="127.0.0.1", port=0, db_path=str(Path(tmpdir) / "http.sqlite"))
            port = httpd.server_address[1]
            thread = threading.Thread(target=httpd.serve_forever, daemon=True)
            thread.start()
            try:
                eval_payload = json.loads(
                    (httpd.engine.project_root / "sample_data" / "skate_ab_eval.json").read_text(encoding="utf-8")
                )
                req = urllib.request.Request(
                    f"http://127.0.0.1:{port}/api/eval/uplift",
                    data=json.dumps(eval_payload).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urllib.request.urlopen(req, timeout=5) as resp:
                    eval_res = json.loads(resp.read().decode("utf-8"))
                self.assertTrue(all(item["decimal_parity"]["passed"] for item in eval_res["extreme_logit_checks"]))
                self.assertEqual(eval_res["arm_evaluation"]["empty_arm_count"], 1)
                self.assertEqual(eval_res["arm_evaluation"]["zero_positive_arm_count"], 1)

                out_path = str(Path(tmpdir) / "exported_ledger.json")
                req_exp = urllib.request.Request(
                    f"http://127.0.0.1:{port}/api/ledger/export",
                    data=json.dumps({"output_path": out_path}).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urllib.request.urlopen(req_exp, timeout=5) as resp:
                    exp_res = json.loads(resp.read().decode("utf-8"))
                self.assertTrue(exp_res["verification"]["valid"])
                self.assertTrue(Path(out_path).is_file())
            finally:
                httpd.shutdown()
                httpd.server_close()
                httpd.engine.store.close()
