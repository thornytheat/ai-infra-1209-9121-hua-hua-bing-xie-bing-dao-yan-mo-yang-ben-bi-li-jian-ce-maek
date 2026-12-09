"""Unit tests for Helmholtz free-energy OOD rejection and empty-arm/zero-positive eval."""

from __future__ import annotations

import math
import unittest

from skate_blade_ab.rink_guard_eval import RinkGuardEvalService


class TestRinkGuardEval(unittest.TestCase):
    def test_helmholtz_free_energy_rejects_ood_and_accepts_in_dist(self) -> None:
        svc = RinkGuardEvalService(energy_threshold=-1.5, temperature=1.0)
        in_dist = svc.evaluate_ood_sample("in_1", [4.8, 0.9, -1.2])
        ood = svc.evaluate_ood_sample("ood_1", [0.02, -0.01, 0.0])

        self.assertFalse(in_dist.is_ood)
        self.assertEqual(in_dist.status_code, "IN_DISTRIBUTION")
        self.assertLess(in_dist.free_energy, -1.5)

        self.assertTrue(ood.is_ood)
        self.assertEqual(ood.status_code, "OOD_REJECTED")
        self.assertGreater(ood.free_energy, -1.5)
        self.assertEqual(ood.rejection_reason, "HELMHOLTZ_ENERGY_EXCEEDED")

    def test_helmholtz_handles_extreme_logits_without_overflow(self) -> None:
        svc = RinkGuardEvalService(energy_threshold=-10.0, temperature=1.0)
        res = svc.evaluate_ood_sample("extreme_1", [500.0, 120.0, -500.0])
        self.assertTrue(math.isfinite(res.free_energy))
        self.assertFalse(res.is_ood)
        self.assertAlmostEqual(sum(res.probabilities), 1.0, places=12)

    def test_temperature_scaling_reduces_ece_on_overconfident_logits(self) -> None:
        svc = RinkGuardEvalService(calibration_bins=5)
        # Overconfident predictions with occasional mistakes -> high T=1.0 ECE, lower at T>1.0
        logits = [
            [4.5, 0.0],
            [4.2, 0.0],
            [4.0, 0.0],
            [3.8, 0.0],
            [3.5, 0.0],
        ]
        labels = [0, 0, 1, 0, 1]
        summary = svc.calibrate_temperature(logits, labels, candidate_temperatures=(1.0, 1.5, 2.0, 3.0))
        self.assertTrue(summary.ece_improved)
        self.assertLess(summary.calibrated_ece, summary.raw_ece)
        self.assertGreater(summary.temperature, 1.0)

    def test_empty_arm_and_zero_positives_safe(self) -> None:
        svc = RinkGuardEvalService()
        empty_res = svc.evaluate_arm_bucket("empty_arm", [], [])
        self.assertEqual(empty_res.status_code, "EMPTY_ARM")
        self.assertEqual(empty_res.f1_score, 0.0)
        self.assertEqual(empty_res.pr_auc, 0.0)
        self.assertEqual(empty_res.ndcg_at_k, 0.0)

        zero_pos_res = svc.evaluate_arm_bucket("all_neg", [0, 0, 0, 0], [0.9, 0.6, 0.2, 0.1])
        self.assertEqual(zero_pos_res.status_code, "ZERO_POSITIVE_LABELS")
        self.assertEqual(zero_pos_res.f1_score, 0.0)
        self.assertEqual(zero_pos_res.pr_auc, 0.0)
        self.assertEqual(zero_pos_res.ndcg_at_k, 0.0)

    def test_no_predicted_positives_returns_defined_status(self) -> None:
        svc = RinkGuardEvalService()
        res = svc.evaluate_arm_bucket("low_scores", [1, 0, 1], [0.2, 0.1, 0.3], k=2, score_threshold=0.8)
        self.assertEqual(res.status_code, "NO_PREDICTED_POSITIVES")
        self.assertEqual(res.f1_score, 0.0)
        self.assertGreater(res.pr_auc, 0.5)
        self.assertGreater(res.ndcg_at_k, 0.5)

    def test_multi_arm_evaluation_aggregates_valid_and_degenerate_buckets(self) -> None:
        svc = RinkGuardEvalService()
        report = svc.evaluate_all_arms(
            {
                "ctrl": {"y_true": [1, 0, 1, 0], "y_score": [0.9, 0.2, 0.8, 0.1]},
                "trt_empty": {"y_true": [], "y_score": []},
                "trt_zero_pos": {"y_true": [0, 0, 0], "y_score": [0.7, 0.3, 0.2]},
            }
        )
        self.assertEqual(report.total_arms, 3)
        self.assertEqual(report.valid_arms, 1)
        self.assertEqual(report.empty_arm_count, 1)
        self.assertEqual(report.zero_positive_arm_count, 1)
        self.assertEqual(report.status_codes_by_arm["ctrl"], "EVAL_OK")
        self.assertEqual(report.status_codes_by_arm["trt_empty"], "EMPTY_ARM")
        self.assertEqual(report.status_codes_by_arm["trt_zero_pos"], "ZERO_POSITIVE_LABELS")
        self.assertAlmostEqual(report.macro_f1, 1.0, places=9)
