"""Unit tests for shifted LogSumExp/Softmax Decimal parity and CUPED uplift estimation."""

from __future__ import annotations

import math
import unittest

from skate_blade_ab.blade_uplift_eval import BladeUpliftEvalService, CupedObservation


class TestBladeUpliftEval(unittest.TestCase):
    def test_extreme_logits_decimal_parity(self) -> None:
        svc = BladeUpliftEvalService(default_temperature=1.0)
        for logits in ([500.0, 498.5, -500.0], [-495.0, -500.0, -497.0], [120.0, -120.0, 0.0]):
            parity = svc.verify_against_decimal_oracle(logits, tolerance=1e-6)
            self.assertTrue(parity.passed)
            self.assertLess(parity.max_prob_abs_error, 1e-6)
            self.assertLess(parity.lse_abs_error, 1e-6)
            self.assertLess(parity.probability_sum_error, 1e-10)

    def test_temperature_scaling_softmax_normalization(self) -> None:
        svc = BladeUpliftEvalService()
        cold = svc.shifted_logsumexp_softmax([4.0, 2.0, 0.0], temperature=0.5)
        warm = svc.shifted_logsumexp_softmax([4.0, 2.0, 0.0], temperature=2.5)
        self.assertGreater(cold.probabilities[0], warm.probabilities[0])
        self.assertAlmostEqual(sum(cold.probabilities), 1.0, places=12)
        self.assertAlmostEqual(sum(warm.probabilities), 1.0, places=12)

    def test_empty_and_non_finite_logits_safe(self) -> None:
        svc = BladeUpliftEvalService()
        empty = svc.shifted_logsumexp_softmax([])
        self.assertEqual(empty.status_code, "EMPTY_LOGITS")
        self.assertEqual(empty.probabilities, ())

        dirty = svc.shifted_logsumexp_softmax([2.0, float("nan"), float("-inf")])
        self.assertEqual(dirty.status_code, "NON_FINITE_LOGITS_SANITIZED")
        self.assertEqual(dirty.sanitized_count, 2)
        self.assertTrue(all(math.isfinite(p) for p in dirty.probabilities))

    def test_cuped_reduces_variance_over_raw_uplift(self) -> None:
        svc = BladeUpliftEvalService()
        # Strong correlation between pre_x and post_y; treatment adds +0.05
        ctrl = [CupedObservation(pre_x=x, post_y=0.4 + 0.8 * x) for x in (0.1, 0.2, 0.3, 0.4, 0.5, 0.6)]
        trt = [CupedObservation(pre_x=x, post_y=0.45 + 0.8 * x) for x in (0.12, 0.22, 0.31, 0.43, 0.49, 0.61)]
        rep = svc.compute_cuped_uplift(ctrl, trt)
        self.assertEqual(rep.status_code, "CUPED_OK")
        self.assertGreater(rep.variance_reduction_ratio, 0.90)
        self.assertLess(rep.cuped_se, rep.raw_se)
        self.assertAlmostEqual(rep.cuped_uplift, 0.05, places=3)

    def test_cuped_zero_covariate_variance_falls_back_gracefully(self) -> None:
        svc = BladeUpliftEvalService()
        ctrl = [CupedObservation(pre_x=0.5, post_y=0.80), CupedObservation(pre_x=0.5, post_y=0.84)]
        trt = [CupedObservation(pre_x=0.5, post_y=0.90), CupedObservation(pre_x=0.5, post_y=0.92)]
        rep = svc.compute_cuped_uplift(ctrl, trt)
        self.assertEqual(rep.status_code, "CUPED_ZERO_COVARIATE_VARIANCE")
        self.assertEqual(rep.theta, 0.0)
        self.assertAlmostEqual(rep.cuped_uplift, rep.raw_uplift, places=9)

    def test_cuped_insufficient_samples(self) -> None:
        svc = BladeUpliftEvalService()
        rep = svc.compute_cuped_uplift([CupedObservation(0.1, 0.8)], [CupedObservation(0.2, 0.9)])
        self.assertEqual(rep.status_code, "CUPED_INSUFFICIENT_SAMPLES")
        self.assertAlmostEqual(rep.raw_uplift, 0.1, places=9)
