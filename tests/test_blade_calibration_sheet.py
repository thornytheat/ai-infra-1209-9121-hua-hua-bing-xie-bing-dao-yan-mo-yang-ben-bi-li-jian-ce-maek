"""Unit tests for pre-game calibration sheet normalization, lineage, and stale guard."""

from __future__ import annotations

import unittest

from skate_blade_ab.blade_calibration_sheet import (
    BladeCalibrationSheetService,
    BladeMeasurementRecord,
    StaleCalibrationConflictError,
    UNIT_INCH,
    UNIT_MM,
)


class TestBladeCalibrationSheet(unittest.TestCase):
    def test_mm_and_inch_normalize_to_identical_mm_series(self) -> None:
        svc = BladeCalibrationSheetService()
        # Same physical readings expressed in mm vs inches.
        mm_record = BladeMeasurementRecord(
            measurement_id="m-mm", unit_key="skate-1", arm_id="trt",
            readings=(0.012, 0.015, 0.011), unit=UNIT_MM, gauge_zero_offset=0.0,
        )
        inch_record = BladeMeasurementRecord(
            measurement_id="m-in", unit_key="skate-1", arm_id="trt",
            readings=tuple(x / 25.4 for x in (0.012, 0.015, 0.011)),
            unit=UNIT_INCH, gauge_zero_offset=0.0,
        )
        mm_series = [n.normalized_mm for n in svc.normalize_measurement(mm_record)]
        inch_series = [n.normalized_mm for n in svc.normalize_measurement(inch_record)]
        for a, b in zip(mm_series, inch_series):
            self.assertAlmostEqual(a, b, places=12)

    def test_gauge_zero_offset_is_removed_deterministically(self) -> None:
        svc = BladeCalibrationSheetService()
        # Optical instrument reporting 100000 + small deltas; offset must be stripped.
        offset_record = BladeMeasurementRecord(
            measurement_id="m-off", unit_key="skate-2", arm_id="trt",
            readings=(100000.012, 100000.015, 100000.011),
            unit=UNIT_MM, gauge_zero_offset=100000.0,
        )
        series = [n.normalized_mm for n in svc.normalize_measurement(offset_record)]
        for got, want in zip(series, [0.012, 0.015, 0.011]):
            self.assertAlmostEqual(got, want, places=9)

    def test_inch_offset_and_mm_offset_agree(self) -> None:
        svc = BladeCalibrationSheetService()
        mm = BladeMeasurementRecord(
            measurement_id="a", unit_key="k", arm_id="arm",
            readings=(100000.02,), unit=UNIT_MM, gauge_zero_offset=100000.0,
        )
        inch = BladeMeasurementRecord(
            measurement_id="b", unit_key="k", arm_id="arm",
            readings=(100000.02 / 25.4,), unit=UNIT_INCH,
            gauge_zero_offset=100000.0 / 25.4,
        )
        self.assertAlmostEqual(
            svc.normalize_measurement(mm)[0].normalized_mm,
            svc.normalize_measurement(inch)[0].normalized_mm,
            places=12,
        )

    def test_stale_sheet_rejected_after_config_rotation(self) -> None:
        svc = BladeCalibrationSheetService()
        svc.seal_sheet("sheet-1", "exp_x", "hash-v1", measurements=[])
        # Concurrent republish rotates the global config hash to hash-v2.
        with self.assertRaises(StaleCalibrationConflictError):
            svc.require_current_sheet("sheet-1", "hash-v2")

    def test_resealing_same_sheet_id_marks_old_revision_superseded(self) -> None:
        svc = BladeCalibrationSheetService()
        svc.seal_sheet("sheet-1", "exp_x", "hash-v1", measurements=[])
        svc.seal_sheet("sheet-1", "exp_x", "hash-v2", measurements=[])
        # New revision is current and signable.
        current = svc.require_current_sheet("sheet-1", "hash-v2")
        self.assertEqual(current.config_hash, "hash-v2")
        with self.assertRaises(StaleCalibrationConflictError):
            svc.require_current_sheet("sheet-1", "hash-v1")

    def test_withdraw_measurement_excludes_it_from_active_series(self) -> None:
        svc = BladeCalibrationSheetService()
        rec = BladeMeasurementRecord(
            measurement_id="m1", unit_key="skate-9", arm_id="trt",
            readings=(0.01, 0.02), unit=UNIT_MM,
        )
        svc.seal_sheet("sheet-1", "exp_x", "hash-v1", measurements=[rec])
        svc.withdraw_measurement("sheet-1", "m1", "sensor drift")
        self.assertEqual(svc.active_measurements("sheet-1"), ())
        self.assertEqual(svc.withdrawn_unit_keys("sheet-1"), ("skate-9",))
        self.assertEqual(svc.normalized_series_mm(svc.get_sheet("sheet-1")), {})

    def test_unsupported_unit_rejected(self) -> None:
        svc = BladeCalibrationSheetService()
        with self.assertRaises(ValueError):
            svc.normalize_reading(1.0, "furlong", 0.0)

    def test_decision_lineage_records_signed_decisions(self) -> None:
        svc = BladeCalibrationSheetService()
        svc.record_signed_decision("m1", "DEC-AAA")
        svc.record_signed_decision("m1", "DEC-BBB")
        self.assertEqual(svc.decisions_relying_on("m1"), ("DEC-AAA", "DEC-BBB"))


if __name__ == "__main__":
    unittest.main()
