"""Unit tests for order-invariant mutex domain and orthogonal layer arbitration."""

from __future__ import annotations

import random
import unittest

from skate_blade_ab.hollow_mutex_matrix import (
    HollowMutexMatrixService,
    MutexCandidateInput,
    MutexDomainPolicy,
)


def _cand(
    exp_key: str,
    layer_id: str,
    mutex_domain: str,
    priority: int,
    specificity: int = 10,
    arm_id: str = "trt_a",
    is_matched: bool = True,
    config_hash: str = "cfg-v1",
) -> MutexCandidateInput:
    return MutexCandidateInput(
        request_id="req-100",
        exp_key=exp_key,
        layer_id=layer_id,
        mutex_domain=mutex_domain,
        priority_rank=priority,
        specificity_score=specificity,
        arm_id=arm_id,
        strategy="test_strat",
        slot=5100,
        version=1,
        config_hash=config_hash,
        is_matched=is_matched,
    )


class TestHollowMutexMatrix(unittest.TestCase):
    def test_order_invariant_arbitration(self) -> None:
        matrix = HollowMutexMatrixService()
        c1 = _cand("exp_roh_hi", "roh_hollow_layer", "blade_geometry_mutex", priority=90, arm_id="trt_roh")
        c2 = _cand("exp_rocker_lo", "rocker_profile_layer", "blade_geometry_mutex", priority=70, arm_id="trt_rocker")
        c3 = _cand("exp_bench_ortho", "jig_dispatch_layer", "workshop_dispatch_ortho", priority=50, arm_id="trt_bench")

        baseline = matrix.arbitrate("req-100", [c1, c2, c3], config_hash="cfg-v1")
        rng = random.Random(42)
        items = [c1, c2, c3]
        for _ in range(10):
            rng.shuffle(items)
            matrix.invalidate_cache("cfg-v1", "shuffle_check")
            shuffled = matrix.arbitrate("req-100", items, config_hash="cfg-v1")
            self.assertEqual(shuffled.view_digest, baseline.view_digest)
            self.assertEqual(
                [a.exp_key for a in shuffled.effective_arms],
                [a.exp_key for a in baseline.effective_arms],
            )
            self.assertEqual(
                [s.exp_key for s in shuffled.suppressed_arms],
                [s.exp_key for s in baseline.suppressed_arms],
            )

    def test_orthogonal_layers_coexist_while_mutex_preempts(self) -> None:
        matrix = HollowMutexMatrixService()
        c_roh = _cand("exp_roh", "roh_hollow_layer", "blade_geometry_mutex", priority=90)
        c_rocker = _cand("exp_rocker", "rocker_profile_layer", "blade_geometry_mutex", priority=70)
        c_bench = _cand("exp_bench", "jig_dispatch_layer", "workshop_dispatch_ortho", priority=50)

        res = matrix.arbitrate("req-100", [c_rocker, c_bench, c_roh], config_hash="cfg-v1")
        effective_keys = {a.exp_key for a in res.effective_arms}
        self.assertEqual(effective_keys, {"exp_roh", "exp_bench"})
        self.assertEqual(len(res.suppressed_arms), 1)
        self.assertEqual(res.suppressed_arms[0].exp_key, "exp_rocker")
        self.assertEqual(res.suppressed_arms[0].suppressed_by_exp, "exp_roh")
        self.assertEqual(res.suppressed_arms[0].reason_code, "MUTEX_DOMAIN_PREEMPTED")

    def test_tie_broken_deterministically_by_specificity_and_key(self) -> None:
        matrix = HollowMutexMatrixService()
        a = _cand("exp_alpha", "roh_hollow_layer", "blade_geometry_mutex", priority=80, specificity=10)
        b = _cand("exp_beta", "roh_hollow_layer", "blade_geometry_mutex", priority=80, specificity=25)
        res_ab = matrix.arbitrate("req-tie", [a, b], config_hash="cfg-tie")
        matrix.invalidate_cache("cfg-tie")
        res_ba = matrix.arbitrate("req-tie", [b, a], config_hash="cfg-tie")
        self.assertEqual(res_ab.effective_arms[0].exp_key, "exp_beta")
        self.assertEqual(res_ba.effective_arms[0].exp_key, "exp_beta")

    def test_config_hash_cache_hit_and_invalidation(self) -> None:
        matrix = HollowMutexMatrixService()
        c1 = _cand("exp_roh", "roh_hollow_layer", "blade_geometry_mutex", priority=90, config_hash="cfg-1")
        first = matrix.arbitrate("req-100", [c1], config_hash="cfg-1")
        second = matrix.arbitrate("req-100", [c1], config_hash="cfg-1")
        self.assertFalse(first.cache_hit)
        self.assertTrue(second.cache_hit)

        cleared = matrix.invalidate_cache(new_config_hash="cfg-2", reason="ROLLBACK")
        self.assertEqual(cleared, 1)
        third = matrix.arbitrate("req-100", [c1], config_hash="cfg-2")
        self.assertFalse(third.cache_hit)
        self.assertEqual(matrix.cache_stats()["invalidations"], 1)

    def test_ineligible_candidates_suppressed_not_blocking_domain(self) -> None:
        matrix = HollowMutexMatrixService()
        ineligible_hi = _cand(
            "exp_hi_expired",
            "roh_hollow_layer",
            "blade_geometry_mutex",
            priority=99,
            is_matched=False,
        )
        eligible_lo = _cand(
            "exp_lo_active",
            "rocker_profile_layer",
            "blade_geometry_mutex",
            priority=60,
            is_matched=True,
        )
        res = matrix.arbitrate("req-100", [ineligible_hi, eligible_lo], config_hash="cfg-elig")
        self.assertEqual([a.exp_key for a in res.effective_arms], ["exp_lo_active"])
        self.assertEqual(res.suppressed_arms[0].exp_key, "exp_hi_expired")
        self.assertTrue(res.suppressed_arms[0].reason_code.startswith("CANDIDATE_NOT_ELIGIBLE"))

    def test_policy_registration_allows_multi_active_when_configured(self) -> None:
        matrix = HollowMutexMatrixService(
            policies=[MutexDomainPolicy(mutex_domain="blade_geometry_mutex", max_active_experiments=2)]
        )
        c1 = _cand("exp_roh", "roh_hollow_layer", "blade_geometry_mutex", priority=90)
        c2 = _cand("exp_rocker", "rocker_profile_layer", "blade_geometry_mutex", priority=70)
        res = matrix.arbitrate("req-100", [c1, c2], config_hash="cfg-multi")
        self.assertEqual({a.exp_key for a in res.effective_arms}, {"exp_roh", "exp_rocker"})
        self.assertEqual(len(matrix.inspect_effective_layers(res)), 2)
