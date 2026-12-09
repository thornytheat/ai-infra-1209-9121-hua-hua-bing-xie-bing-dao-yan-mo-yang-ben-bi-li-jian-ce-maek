"""Unit tests for per-skate stop-grinding adjudication, stale calibration, and re-adjudication."""

from __future__ import annotations

import unittest

from skate_blade_ab.blade_calibration_sheet import (
    BladeCalibrationSheetService,
    StaleCalibrationConflictError,
)
from skate_blade_ab.edgebite_breaker_gate import (
    BladeUnitObservation,
    BreakerPolicyConfig,
    EdgeBiteBreakerGateService,
)


def _gate() -> EdgeBiteBreakerGateService:
    return EdgeBiteBreakerGateService(
        BreakerPolicyConfig(
            unit_min_observations=8,
            unit_confirmed_edge_bite_rate=0.25,
            unit_strong_edge_bite_count=3,
            max_edge_levelness_mm=0.08,
        )
    )


class TestPerUnitAdjudication(unittest.TestCase):
    def test_confirmed_edge_bite_is_halted(self) -> None:
        gate = _gate()
        # 10 jobs, 3 confirmed edge bites => 30% rate and strong count.
        obs = BladeUnitObservation(
            unit_key="skate-halt", arm_id="trt", total_jobs=10,
            edge_bite_evidence=3, rocker_jump_flags=0, rework_count=3,
            mean_edge_delta_mm=0.02, measurement_id="m-halt",
        )
        verdict = gate.adjudicate_unit("exp_x", obs, config_hash="h1")
        self.assertTrue(verdict.should_halt)
        self.assertEqual(verdict.status_code, "HALT_GRIND")

    def test_thin_rocker_jump_evidence_is_released(self) -> None:
        gate = _gate()
        # High-rocker jump blade, zero confirmed edge bite, thin evidence only.
        obs = BladeUnitObservation(
            unit_key="skate-jump", arm_id="trt", total_jobs=12,
            edge_bite_evidence=0, rocker_jump_flags=2, rework_count=0,
            mean_edge_delta_mm=0.02, measurement_id="m-jump",
        )
        verdict = gate.adjudicate_unit("exp_x", obs, config_hash="h1")
        self.assertFalse(verdict.should_halt)
        self.assertEqual(verdict.status_code, "RELEASE_TO_COMPETE")
        self.assertIn("THIN_ROCKER_JUMP_EVIDENCE_RELEASED", verdict.decision_reasons)

    def test_insufficient_volume_is_inconclusive_never_halt(self) -> None:
        gate = _gate()
        obs = BladeUnitObservation(
            unit_key="skate-small", arm_id="trt", total_jobs=3,
            edge_bite_evidence=1, rocker_jump_flags=1, rework_count=1,
        )
        verdict = gate.adjudicate_unit("exp_x", obs, config_hash="h1")
        self.assertFalse(verdict.should_halt)
        self.assertEqual(verdict.status_code, "INCONCLUSIVE_WATCH")

    def test_mixed_batch_scopes_halts_to_risky_skates_only(self) -> None:
        gate = _gate()
        observations = [
            BladeUnitObservation("s-halt", "trt", 10, edge_bite_evidence=4, measurement_id="m1"),
            BladeUnitObservation("s-jump", "trt", 12, edge_bite_evidence=0, rocker_jump_flags=3,
                                  measurement_id="m2"),
            BladeUnitObservation("s-ok", "trt", 20, edge_bite_evidence=0, measurement_id="m3"),
        ]
        report = gate.adjudicate_batch("exp_x", observations, config_hash="h1")
        self.assertEqual(report.total_units, 3)
        self.assertEqual(report.halted_count, 1)
        self.assertEqual(report.halted_unit_keys, ("s-halt",))
        self.assertEqual(report.released_count, 2)

    def test_streaming_and_full_batch_agree(self) -> None:
        gate_full = _gate()
        gate_stream = _gate()
        observations = [
            BladeUnitObservation(f"s-{i}", "trt", 10,
                                  edge_bite_evidence=(4 if i % 5 == 0 else 0),
                                  rocker_jump_flags=(2 if i % 7 == 0 else 0),
                                  measurement_id=f"m-{i}")
            for i in range(200)
        ]
        full = gate_full.adjudicate_batch("exp_x", observations, config_hash="h1")
        stream = gate_stream.adjudicate_batch_streaming("exp_x", iter(list(observations)),
                                                        config_hash="h1")
        self.assertEqual(full.halted_count, stream.halted_count)
        self.assertEqual(full.halted_unit_keys, stream.halted_unit_keys)
        self.assertEqual(full.released_count, stream.released_count)
        self.assertEqual(full.inconclusive_count, stream.inconclusive_count)


class TestStaleCalibrationGuard(unittest.TestCase):
    def test_stale_calibration_cannot_sign_rollback(self) -> None:
        calibration = BladeCalibrationSheetService()
        gate = EdgeBiteBreakerGateService(calibration_service=calibration)
        from skate_blade_ab.edgebite_breaker_gate import ArmReworkTelemetry
        calibration.seal_sheet("sheet-1", "exp_x", "hash-v1", measurements=[])
        ctrl = ArmReworkTelemetry("ctrl", total_jobs=120, rework_count=3, is_control=True)
        trt = ArmReworkTelemetry("trt", total_jobs=120, rework_count=24, mean_edge_delta_mm=0.14)
        # Active config moved to hash-v2 while the sheet is still sealed at v1.
        with self.assertRaises(StaleCalibrationConflictError):
            gate.evaluate_arm("exp_x", trt, ctrl, config_hash="hash-v2",
                              calibration_sheet_id="sheet-1")

    def test_current_calibration_signs_certificate_with_fingerprint(self) -> None:
        calibration = BladeCalibrationSheetService()
        gate = EdgeBiteBreakerGateService(calibration_service=calibration)
        from skate_blade_ab.edgebite_breaker_gate import ArmReworkTelemetry
        calibration.seal_sheet("sheet-1", "exp_x", "hash-v1", measurements=[])
        ctrl = ArmReworkTelemetry("ctrl", total_jobs=120, rework_count=3, is_control=True)
        trt = ArmReworkTelemetry("trt", total_jobs=120, rework_count=24, mean_edge_delta_mm=0.14)
        verdict = gate.evaluate_arm("exp_x", trt, ctrl, config_hash="hash-v1",
                                    calibration_sheet_id="sheet-1")
        self.assertTrue(verdict.should_trip)
        assert verdict.certificate is not None
        self.assertEqual(verdict.certificate.calibration_sheet_id, "sheet-1")
        self.assertTrue(verdict.certificate.calibration_fingerprint)


class TestReadjudication(unittest.TestCase):
    def _seal_with_record(self, calibration: BladeCalibrationSheetService,
                          measurement_id: str, unit_key: str) -> None:
        from skate_blade_ab.blade_calibration_sheet import BladeMeasurementRecord
        record = BladeMeasurementRecord(
            measurement_id=measurement_id, unit_key=unit_key, arm_id="trt",
            readings=(0.01, 0.02),
        )
        calibration.seal_sheet("sheet-1", "exp_x", "h1", measurements=[record])

    def test_withdrawal_vacates_then_revises_halt_to_release(self) -> None:
        calibration = BladeCalibrationSheetService()
        gate = EdgeBiteBreakerGateService(calibration_service=calibration)
        obs = BladeUnitObservation(
            "skate-1", "trt", 10, edge_bite_evidence=4, measurement_id="m-bad",
        )
        first = gate.adjudicate_unit("exp_x", obs, config_hash="h1")
        self.assertTrue(first.should_halt)

        self._seal_with_record(calibration, "m-bad", "skate-1")
        # The m-bad measurement is withdrawn as out-of-tolerance.
        calibration.withdraw_measurement("sheet-1", "m-bad", "gauge mis-calibration")

        # Replacement evidence shows no confirmed edge bite (thin rocker jump only).
        replacement = BladeUnitObservation(
            "skate-1", "trt", 12, edge_bite_evidence=0, rocker_jump_flags=2,
            measurement_id="m-good",
        )
        report = gate.re_adjudicate_after_withdrawal(
            exp_key="exp_x", sheet_id="sheet-1",
            withdrawn_measurement_ids=["m-bad"],
            replacement_observations=[replacement], config_hash="h1",
        )
        self.assertEqual(report.vacated_decisions, (first.decision_key,))
        self.assertEqual(report.revised_decisions, (report.unit_verdicts[0].decision_key,))
        self.assertEqual(report.halted_unit_keys, ())
        self.assertEqual(report.released_unit_keys, ("skate-1",))
        self.assertFalse(report.unit_verdicts[0].should_halt)

    def test_withdrawal_keeps_halt_when_edge_bite_still_confirmed(self) -> None:
        calibration = BladeCalibrationSheetService()
        gate = EdgeBiteBreakerGateService(calibration_service=calibration)
        obs = BladeUnitObservation("skate-2", "trt", 10, edge_bite_evidence=5,
                                    measurement_id="m-bad")
        first = gate.adjudicate_unit("exp_x", obs, config_hash="h1")
        self._seal_with_record(calibration, "m-bad", "skate-2")
        calibration.withdraw_measurement("sheet-1", "m-bad", "drift")
        replacement = BladeUnitObservation("skate-2", "trt", 10, edge_bite_evidence=4,
                                            measurement_id="m-good")
        report = gate.re_adjudicate_after_withdrawal(
            "exp_x", "sheet-1", ["m-bad"], [replacement], config_hash="h1",
        )
        self.assertEqual(report.reaffirmed_decisions, (report.unit_verdicts[0].decision_key,))
        self.assertEqual(report.halted_unit_keys, ("skate-2",))


if __name__ == "__main__":
    unittest.main()
