"""Unit tests for Chi-square SRM probe and Welford edge-levelness stability monitor."""

from __future__ import annotations

import math
import unittest

from skate_blade_ab.rocker_srm_probe import ArmTrafficCount, RockerSrmProbeService


class TestRockerSrmProbe(unittest.TestCase):
    def test_balanced_traffic_passes_srm(self) -> None:
        probe = RockerSrmProbeService(srm_alpha=0.001)
        res = probe.check_srm(
            "exp_roh_v3",
            [
                ArmTrafficCount("ctrl", observed_count=5020, expected_ratio=0.5),
                ArmTrafficCount("trt", observed_count=4980, expected_ratio=0.5),
            ],
        )
        self.assertFalse(res.srm_detected)
        self.assertEqual(res.status_code, "SRM_BALANCED")
        self.assertGreater(res.p_value, 0.5)

    def test_skewed_traffic_triggers_srm(self) -> None:
        probe = RockerSrmProbeService(srm_alpha=0.001)
        res = probe.check_srm(
            "exp_roh_v3",
            [
                ArmTrafficCount("ctrl", observed_count=5450, expected_ratio=0.5),
                ArmTrafficCount("trt", observed_count=4550, expected_ratio=0.5),
            ],
        )
        self.assertTrue(res.srm_detected)
        self.assertEqual(res.status_code, "SRM_DETECTED")
        self.assertLess(res.p_value, 1e-6)

    def test_welford_large_offset_and_zero_variance(self) -> None:
        probe = RockerSrmProbeService(welford_eps=1e-9)
        offset_readings = [1e5 + 0.001, 1e5 + 0.002, 1e5 + 0.003, 1e5 + 0.004, 1e5 + 0.005]
        rep_offset = probe.analyze_edge_levelness("trt_adaptive_roh", offset_readings)
        self.assertEqual(rep_offset.status_code, "EDGE_VARIANCE_STABLE")
        self.assertAlmostEqual(rep_offset.mean_mm, 1e5 + 0.003, places=9)
        self.assertAlmostEqual(rep_offset.variance_mm2, 2.5e-6, places=11)
        self.assertTrue(all(math.isfinite(z) for z in rep_offset.normalized_z_scores))

        constant_readings = [1e5 + 0.02, 1e5 + 0.02, 1e5 + 0.02, 1e5 + 0.02]
        rep_const = probe.analyze_edge_levelness("ctrl_const", constant_readings)
        self.assertEqual(rep_const.status_code, "ZERO_VARIANCE_DEGENERATE")
        self.assertEqual(rep_const.variance_mm2, 0.0)
        self.assertTrue(all(z == 0.0 and math.isfinite(z) for z in rep_const.normalized_z_scores))

    def test_non_finite_readings_filtered_safely(self) -> None:
        probe = RockerSrmProbeService()
        rep = probe.analyze_edge_levelness(
            "trt_noisy",
            [0.01, float("nan"), 0.03, float("inf"), 0.02],
        )
        self.assertEqual(rep.sample_count, 3)
        self.assertEqual(rep.filtered_count, 2)
        self.assertEqual(rep.status_code, "NON_FINITE_READING_FILTERED")
        self.assertAlmostEqual(rep.mean_mm, 0.02, places=9)

    def test_parallel_welford_merge_matches_single_pass(self) -> None:
        probe = RockerSrmProbeService()
        seq = [1e5 + 0.011, 1e5 + 0.019, 1e5 + 0.014, 1e5 + 0.025, 1e5 + 0.009, 1e5 + 0.018]
        full = probe.create_accumulator()
        for v in seq:
            probe.update_welford(full, v)

        left = probe.create_accumulator()
        right = probe.create_accumulator()
        for v in seq[:3]:
            probe.update_welford(left, v)
        for v in seq[3:]:
            probe.update_welford(right, v)
        merged = probe.merge_welford(left, right)

        self.assertEqual(merged.count, full.count)
        self.assertAlmostEqual(merged.mean, full.mean, places=12)
        self.assertAlmostEqual(merged.variance(), full.variance(), places=12)

    def test_invalid_srm_counts_handled_without_crash(self) -> None:
        probe = RockerSrmProbeService()
        rep = probe.probe_experiment(
            "exp_empty",
            [ArmTrafficCount("only_one", 0, 1.0)],
            {"only_one": []},
        )
        self.assertFalse(rep.overall_healthy)
        self.assertEqual(rep.srm_result.status_code, "SRM_INVALID_INPUT")
        self.assertEqual(rep.edge_reports["only_one"].status_code, "EMPTY_OBSERVATIONS")
