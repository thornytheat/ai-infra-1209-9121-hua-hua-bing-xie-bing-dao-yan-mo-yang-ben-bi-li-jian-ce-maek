"""Unit tests for edge-bite rework guardrail circuit-breaker and config_hash cache."""

from __future__ import annotations

import unittest

from skate_blade_ab.edgebite_breaker_gate import (
    ArmReworkTelemetry,
    BreakerPolicyConfig,
    EdgeBiteBreakerGateService,
)


class TestEdgeBiteBreakerGate(unittest.TestCase):
    def test_healthy_treatment_holds_green(self) -> None:
        gate = EdgeBiteBreakerGateService(BreakerPolicyConfig(min_observations=40, max_rework_rate=0.065))
        ctrl = ArmReworkTelemetry("ctrl", total_jobs=120, rework_count=3, mean_edge_delta_mm=0.015, is_control=True)
        trt = ArmReworkTelemetry("trt", total_jobs=120, rework_count=3, mean_edge_delta_mm=0.016)
        verdict = gate.evaluate_arm("exp_roh", trt, ctrl, config_hash="h1")
        self.assertFalse(verdict.should_trip)
        self.assertEqual(verdict.status_code, "HOLD_GREEN")
        self.assertIsNone(verdict.certificate)

    def test_severe_edgebite_rework_spike_trips_and_issues_certificate(self) -> None:
        gate = EdgeBiteBreakerGateService(BreakerPolicyConfig(min_observations=40, max_rework_rate=0.065))
        ctrl = ArmReworkTelemetry("ctrl_roh", total_jobs=120, rework_count=3, mean_edge_delta_mm=0.015, is_control=True)
        trt = ArmReworkTelemetry("trt_roh", total_jobs=120, rework_count=24, mean_edge_delta_mm=0.14)
        verdict = gate.evaluate_arm("exp_roh", trt, ctrl, config_hash="h1")
        self.assertTrue(verdict.should_trip)
        self.assertEqual(verdict.status_code, "TRIP_ROLLBACK")
        self.assertIsNotNone(verdict.certificate)
        assert verdict.certificate is not None
        self.assertEqual(verdict.certificate.rollback_to_arm, "ctrl_roh")
        self.assertTrue(verdict.certificate.certificate_id.startswith("CERT-"))

    def test_moderate_breach_requires_consecutive_streak(self) -> None:
        gate = EdgeBiteBreakerGateService(
            BreakerPolicyConfig(min_observations=40, max_rework_rate=0.065, consecutive_breach_limit=2)
        )
        ctrl = ArmReworkTelemetry("ctrl", total_jobs=200, rework_count=10, mean_edge_delta_mm=0.02, is_control=True)
        trt_1 = ArmReworkTelemetry("trt", total_jobs=200, rework_count=15, mean_edge_delta_mm=0.09)
        trt_2 = ArmReworkTelemetry("trt", total_jobs=202, rework_count=16, mean_edge_delta_mm=0.09)

        v1 = gate.evaluate_arm("exp_roh", trt_1, ctrl, config_hash="h1", use_cache=False)
        self.assertFalse(v1.should_trip)
        self.assertEqual(v1.status_code, "WARN_WATCH")
        self.assertEqual(v1.breach_streak, 1)

        v2 = gate.evaluate_arm("exp_roh", trt_2, ctrl, config_hash="h1", use_cache=False)
        self.assertTrue(v2.should_trip)
        self.assertEqual(v2.status_code, "TRIP_ROLLBACK")
        self.assertEqual(v2.breach_streak, 2)

    def test_dirty_telemetry_quarantined_without_tripping(self) -> None:
        gate = EdgeBiteBreakerGateService()
        dirty_impossible = ArmReworkTelemetry("trt_bad", total_jobs=10, rework_count=15, mean_edge_delta_mm=0.02)
        dirty_nan = ArmReworkTelemetry("trt_nan", total_jobs=50, rework_count=2, mean_edge_delta_mm=float("nan"))

        v1 = gate.evaluate_arm("exp_roh", dirty_impossible, config_hash="h1")
        v2 = gate.evaluate_arm("exp_roh", dirty_nan, config_hash="h1")
        self.assertFalse(v1.should_trip)
        self.assertEqual(v1.status_code, "DIRTY_METRIC_QUARANTINED")
        self.assertFalse(v2.should_trip)
        self.assertEqual(v2.status_code, "DIRTY_METRIC_QUARANTINED")

    def test_insufficient_volume_gated(self) -> None:
        gate = EdgeBiteBreakerGateService(BreakerPolicyConfig(min_observations=50))
        small = ArmReworkTelemetry("trt_early", total_jobs=12, rework_count=4, mean_edge_delta_mm=0.05)
        verdict = gate.evaluate_arm("exp_roh", small, config_hash="h1")
        self.assertFalse(verdict.should_trip)
        self.assertEqual(verdict.status_code, "INSUFFICIENT_VOLUME")

    def test_config_hash_cache_invalidation_clears_verdicts(self) -> None:
        gate = EdgeBiteBreakerGateService()
        ctrl = ArmReworkTelemetry("ctrl", total_jobs=100, rework_count=2, is_control=True)
        trt = ArmReworkTelemetry("trt", total_jobs=100, rework_count=3)
        v1 = gate.evaluate_arm("exp_roh", trt, ctrl, config_hash="cfg-A")
        v2 = gate.evaluate_arm("exp_roh", trt, ctrl, config_hash="cfg-A")
        self.assertFalse(v1.cache_hit)
        self.assertTrue(v2.cache_hit)

        cleared = gate.invalidate_cache(new_config_hash="cfg-B", reason="PUBLISH_V2")
        self.assertEqual(cleared, 1)
        v3 = gate.evaluate_arm("exp_roh", trt, ctrl, config_hash="cfg-B")
        self.assertFalse(v3.cache_hit)
        self.assertEqual(gate.cache_stats()["active_config_hash"], "cfg-B")
