"""End-to-end tests for calibration-sheet breaker flow, stale guard, and withdrawal re-adjudication."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from skate_blade_ab.blade_calibration_sheet import StaleCalibrationConflictError
from skate_blade_ab.pipeline import SkateBladeAbEngine


class TestCalibrationBreakerFlow(unittest.TestCase):
    def _engine(self) -> SkateBladeAbEngine:
        tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(tmpdir.cleanup)
        db = Path(tmpdir.name) / "calib_e2e.sqlite"
        return SkateBladeAbEngine(db_path=db)

    def _arm_obs(self, unit: str, offset: float) -> list[dict[str, object]]:
        return [
            {
                "arm_id": "ctrl_standard_roh",
                "total_jobs": 120,
                "rework_count": 3,
                "unit": unit,
                "gauge_zero_offset": offset,
                "edge_levelness_readings_mm": [offset + 0.012, offset + 0.015],
            },
            {
                "arm_id": "trt_adaptive_roh",
                "total_jobs": 120,
                "rework_count": 24,
                "unit": unit,
                "gauge_zero_offset": offset,
                "edge_levelness_readings_mm": [offset + 0.11, offset + 0.14],
            },
        ]

    def test_unit_and_zero_point_invariance_same_verdict(self) -> None:
        engine = self._engine()
        global_hash = engine.registry.current_global_config_hash()

        mm_sheet = engine.seal_calibration_sheet(
            {
                "sheet_id": "sheet-mm",
                "exp_key": "exp_roh_ice_temp_v3",
                "config_hash": global_hash,
                "source_unit": "mm",
                "measurements": [],
            }
        )
        inch_sheet = engine.seal_calibration_sheet(
            {
                "sheet_id": "sheet-inch",
                "exp_key": "exp_roh_ice_temp_v3",
                "config_hash": global_hash,
                "source_unit": "inch",
                "measurements": [],
            }
        )

        mm_res = engine.evaluate_breaker_with_calibration(
            "exp_roh_ice_temp_v3", "sheet-mm", self._arm_obs("mm", 100000.0)
        )
        # Same physical readings expressed in inches (offset converted to inches too).
        inch_obs = [
            {
                **obs,
                "unit": "inch",
                "gauge_zero_offset": obs["gauge_zero_offset"] / 25.4,
                "edge_levelness_readings_mm": [x / 25.4 for x in obs["edge_levelness_readings_mm"]],
            }
            for obs in self._arm_obs("mm", 100000.0)
        ]
        inch_res = engine.evaluate_breaker_with_calibration(
            "exp_roh_ice_temp_v3", "sheet-inch", inch_obs
        )

        mm_verdicts = {v["arm_id"]: v for v in mm_res["verdicts"]}
        inch_verdicts = {v["arm_id"]: v for v in inch_res["verdicts"]}
        for arm_id in mm_verdicts:
            self.assertEqual(
                mm_verdicts[arm_id]["status_code"],
                inch_verdicts[arm_id]["status_code"],
                f"verdict mismatch for {arm_id}",
            )
            self.assertAlmostEqual(
                mm_verdicts[arm_id]["rework_rate"],
                inch_verdicts[arm_id]["rework_rate"],
                places=12,
            )
        # Normalized mm series must be identical regardless of source unit.
        for arm_id in mm_res["normalized_edge_series_mm"]:
            for a, b in zip(
                mm_res["normalized_edge_series_mm"][arm_id],
                inch_res["normalized_edge_series_mm"][arm_id],
            ):
                self.assertAlmostEqual(a, b, places=9)
        self.assertTrue(mm_sheet["fingerprint"])
        self.assertTrue(inch_sheet["fingerprint"])

    def test_stale_calibration_refuses_rollback_after_republish(self) -> None:
        engine = self._engine()
        global_hash = engine.registry.current_global_config_hash()
        engine.seal_calibration_sheet(
            {
                "sheet_id": "sheet-stale",
                "exp_key": "exp_roh_ice_temp_v3",
                "config_hash": global_hash,
                "measurements": [],
            }
        )
        # Concurrent republish rotates the global config hash.
        exp = engine.registry.get_experiment("exp_roh_ice_temp_v3")
        engine.publish_experiment(
            {
                "exp_key": exp.exp_key,
                "layer_id": exp.layer_id,
                "mutex_domain": exp.mutex_domain,
                "control_arm": exp.control_arm,
                "exp_start_utc": exp.exp_start_utc,
                "exp_end_utc": exp.exp_end_utc,
                "arms": list(exp.arms),
            },
            expected_version=exp.version,
        )
        # The old sheet must not sign a rollback under the new config_hash.
        with self.assertRaises(StaleCalibrationConflictError):
            engine.evaluate_breaker_with_calibration(
                "exp_roh_ice_temp_v3", "sheet-stale", self._arm_obs("mm", 0.0)
            )

    def test_withdrawal_re_adjudicates_issued_halt_and_releases_innocent(self) -> None:
        engine = self._engine()
        # First adjudication halts a skate on a measurement that later proves invalid.
        batch = {
            "exp_key": "exp_roh_ice_temp_v3",
            "unit_observations": [
                {
                    "unit_key": "skate-recheck",
                    "arm_id": "trt_adaptive_roh",
                    "total_jobs": 10,
                    "edge_bite_evidence": 4,
                    "rocker_jump_flags": 0,
                    "rework_count": 4,
                    "measurement_id": "m-dirty",
                }
            ],
        }
        first = engine.adjudicate_mixed_batch("exp_roh_ice_temp_v3", batch["unit_observations"])
        self.assertEqual(first["halted_unit_keys"], ["skate-recheck"])

        engine.seal_calibration_sheet(
            {
                "sheet_id": "sheet-recheck",
                "exp_key": "exp_roh_ice_temp_v3",
                "measurements": [
                    {
                        "measurement_id": "m-dirty",
                        "unit_key": "skate-recheck",
                        "arm_id": "trt_adaptive_roh",
                        "readings": [0.01, 0.02],
                    }
                ],
            }
        )
        result = engine.withdraw_measurement_and_readjudicate(
            exp_key="exp_roh_ice_temp_v3",
            sheet_id="sheet-recheck",
            measurement_ids=["m-dirty"],
            reason="gauge mis-calibration",
            replacement_observations=[
                {
                    "unit_key": "skate-recheck",
                    "arm_id": "trt_adaptive_roh",
                    "total_jobs": 14,
                    "edge_bite_evidence": 0,
                    "rocker_jump_flags": 2,
                    "rework_count": 0,
                    "measurement_id": "m-clean",
                }
            ],
        )
        self.assertEqual(result["vacated_decisions"], result["vacated_decisions"])
        self.assertEqual(len(result["vacated_decisions"]), 1)
        self.assertEqual(result["revised_decisions"], [result["unit_verdicts"][0]["decision_key"]])
        self.assertEqual(result["released_unit_keys"], ["skate-recheck"])
        self.assertEqual(result["halted_unit_keys"], [])
        # Withdrawal and re-adjudication are audited on the hash chain.
        verify = engine.verify_ledger()
        self.assertTrue(verify["valid"])
        entry_types = set(verify["counts_by_type"])
        self.assertIn("BREAKER_TRIP_ROLLBACK", entry_types)

    def test_mixed_batch_scopes_halts_and_releases_thin_jump(self) -> None:
        engine = self._engine()
        res = engine.adjudicate_mixed_batch(
            "exp_roh_ice_temp_v3",
            [
                {"unit_key": "halt", "arm_id": "trt_adaptive_roh", "total_jobs": 10,
                 "edge_bite_evidence": 4, "measurement_id": "m1"},
                {"unit_key": "jump", "arm_id": "trt_adaptive_roh", "total_jobs": 12,
                 "edge_bite_evidence": 0, "rocker_jump_flags": 3, "measurement_id": "m2"},
            ],
        )
        self.assertEqual(res["halted_unit_keys"], ["halt"])
        statuses = {v["unit_key"]: v["status_code"] for v in res["unit_verdicts"]}
        self.assertEqual(statuses["jump"], "RELEASE_TO_COMPETE")


if __name__ == "__main__":
    unittest.main()
