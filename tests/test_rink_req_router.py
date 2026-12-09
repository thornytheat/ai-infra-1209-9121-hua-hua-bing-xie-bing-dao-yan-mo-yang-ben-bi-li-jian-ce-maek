"""Unit tests for deterministic salted bucketing and UTC half-open window routing."""

from __future__ import annotations

import unittest

from skate_blade_ab.rink_req_router import (
    ArmAllocationSpec,
    ExperimentWindowSpec,
    RinkReqRouterService,
    RoutingRequestEnvelope,
)


def _sample_spec(
    exp_key: str = "exp_roh_v1",
    layer_id: str = "roh_hollow_layer",
    start: str = "2026-06-01T00:00:00Z",
    end: str = "2026-07-01T00:00:00Z",
    slot_a: tuple[int, int] = (0, 5000),
    slot_b: tuple[int, int] = (5000, 10000),
    status: str = "ACTIVE",
) -> ExperimentWindowSpec:
    return ExperimentWindowSpec(
        exp_key=exp_key,
        layer_id=layer_id,
        mutex_domain="blade_geometry_mutex",
        priority_rank=90,
        specificity_score=10,
        status=status,
        version=1,
        exp_start_utc=start,
        exp_end_utc=end,
        control_arm="ctrl_arm",
        arms=(
            ArmAllocationSpec("ctrl_arm", slot_a[0], slot_a[1], 0.5, "fixed_roh"),
            ArmAllocationSpec("trt_arm", slot_b[0], slot_b[1], 0.5, "adaptive_roh"),
        ),
        config_hash="hash-1",
    )


def _sample_req(request_id: str = "r1", skater_id: str = "sk_01", ts: str = "2026-06-15T12:00:00Z") -> RoutingRequestEnvelope:
    return RoutingRequestEnvelope(
        request_id=request_id,
        skater_id=skater_id,
        blade_serial="JW-100",
        discipline="freestyle",
        blade_profile="parabolic",
        requested_roh_mm=11.0,
        rocker_radius_ft=8.0,
        ice_hardness_c=-5.0,
        request_ts_utc=ts,
    )


class TestRinkReqRouter(unittest.TestCase):
    def test_deterministic_salted_bucketing_reproducible(self) -> None:
        router = RinkReqRouterService(routing_salt="rink-salt-alpha", total_slots=10000)
        slot_1 = router.compute_bucket_slot("roh_hollow_layer", "skater_chen_01")
        slot_2 = router.compute_bucket_slot("roh_hollow_layer", "skater_chen_01")
        slot_diff_layer = router.compute_bucket_slot("rocker_profile_layer", "skater_chen_01")
        self.assertEqual(slot_1, slot_2)
        self.assertGreaterEqual(slot_1, 0)
        self.assertLess(slot_1, 10000)
        self.assertNotEqual(slot_1, slot_diff_layer)

    def test_utc_half_open_window_boundary_exclusion(self) -> None:
        router = RinkReqRouterService()
        spec = _sample_spec(start="2026-06-01T00:00:00Z", end="2026-06-10T00:00:00Z")
        at_start = _sample_req("r_start", ts="2026-06-01T00:00:00Z")
        at_end = _sample_req("r_end", ts="2026-06-10T00:00:00Z")
        at_plus8_equiv = _sample_req("r_tz", ts="2026-06-10T07:59:59+08:00")

        res_start, _, err_s = router.route_request(at_start, [spec])
        res_end, _, err_e = router.route_request(at_end, [spec])
        res_tz, _, err_tz = router.route_request(at_plus8_equiv, [spec])

        self.assertIsNone(err_s)
        self.assertIsNone(err_e)
        self.assertIsNone(err_tz)
        self.assertTrue(res_start[0].is_matched)
        self.assertFalse(res_end[0].is_matched)
        self.assertEqual(res_end[0].reason_code, "OUTSIDE_HALF_OPEN_WINDOW")
        self.assertTrue(res_tz[0].is_matched)
        self.assertEqual(res_tz[0].normalized_ts_utc, "2026-06-09T23:59:59Z")

    def test_adjacent_half_open_windows_do_not_overlap(self) -> None:
        router = RinkReqRouterService()
        w1 = _sample_spec(exp_key="exp_june_a", start="2026-06-01T00:00:00Z", end="2026-06-15T00:00:00Z")
        w2 = _sample_spec(exp_key="exp_june_b", start="2026-06-15T00:00:00Z", end="2026-07-01T00:00:00Z")
        conflicts = router.detect_window_overlaps([w1, w2])
        self.assertEqual(conflicts, [])

    def test_overlapping_windows_flagged(self) -> None:
        router = RinkReqRouterService()
        w1 = _sample_spec(
            exp_key="exp_roh_a",
            start="2026-06-01T00:00:00Z",
            end="2026-06-20T00:00:00Z",
            slot_a=(0, 3000),
            slot_b=(3000, 6000),
        )
        w2 = _sample_spec(
            exp_key="exp_roh_b",
            start="2026-06-10T00:00:00+00:00",
            end="2026-06-30T00:00:00Z",
            slot_a=(4000, 7000),
            slot_b=(7000, 10000),
        )
        conflicts = router.detect_window_overlaps([w1, w2])
        self.assertEqual(len(conflicts), 1)
        self.assertEqual(conflicts[0].reason_code, "WINDOW_OVERLAP_CONFLICT")
        self.assertEqual(conflicts[0].overlap_start_utc, "2026-06-10T00:00:00Z")
        self.assertEqual(conflicts[0].overlap_end_utc, "2026-06-20T00:00:00Z")
        self.assertEqual(conflicts[0].slot_overlap_start, 4000)
        self.assertEqual(conflicts[0].slot_overlap_end, 6000)

        cands, _, _ = router.route_request(_sample_req(), [w1, w2], reject_on_overlap=True)
        self.assertTrue(all(not c.is_matched and c.reason_code == "WINDOW_OVERLAP_CONFLICT" for c in cands))

    def test_naive_timestamp_rejected(self) -> None:
        router = RinkReqRouterService()
        spec = _sample_spec()
        req = _sample_req(ts="2026-06-15T12:00:00")
        cands, _, err = router.route_request(req, [spec])
        self.assertEqual(cands, [])
        self.assertIsNotNone(err)
        self.assertIn("INVALID_TIMESTAMP_TZ", err or "")

    def test_rolled_back_experiment_routes_to_control_arm(self) -> None:
        router = RinkReqRouterService()
        spec = _sample_spec(status="ROLLED_BACK")
        batch = router.route_batch(
            [_sample_req(skater_id=f"sk_{i}") for i in range(25)],
            [spec],
        )
        self.assertEqual(batch.matched_requests, 25)
        for cands in batch.candidates_by_request.values():
            self.assertEqual(cands[0].arm_id, "ctrl_arm")
            self.assertEqual(cands[0].reason_code, "ROLLED_BACK_TO_CONTROL")
