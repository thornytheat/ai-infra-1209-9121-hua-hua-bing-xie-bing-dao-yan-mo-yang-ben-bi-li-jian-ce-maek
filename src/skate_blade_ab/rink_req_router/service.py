"""Deterministic SHA-256 salted hash router with UTC half-open window enforcement."""

from __future__ import annotations

from datetime import datetime, timezone
import hashlib
from typing import Iterable

from skate_blade_ab.rink_wal_store import parse_utc_timestamp

from .contracts import (
    ExperimentWindowSpec,
    ROUTER_REASON_INACTIVE,
    ROUTER_REASON_INVALID_TS,
    ROUTER_REASON_NO_ARM_SLOT,
    ROUTER_REASON_OK,
    ROUTER_REASON_OUTSIDE_WINDOW,
    ROUTER_REASON_OVERLAP,
    RoutedCandidateArm,
    RouterBatchReport,
    RoutingRequestEnvelope,
    WindowOverlapConflict,
)


class RinkReqRouterService:
    """Deterministic traffic bucketing engine with UTC half-open interval checks."""

    def __init__(self, routing_salt: str = "rink-sharpen-2026-salt", total_slots: int = 10000) -> None:
        if not routing_salt:
            raise ValueError("routing_salt must not be empty")
        if total_slots <= 0:
            raise ValueError("total_slots must be positive")
        self.routing_salt = routing_salt
        self.total_slots = total_slots

    def compute_bucket_slot(self, layer_id: str, unit_key: str, salt_override: str | None = None) -> int:
        """Compute deterministic slot in [0, total_slots) via SHA-256 salted hash."""
        salt = salt_override if salt_override is not None else self.routing_salt
        material = f"{salt}:{layer_id}:{unit_key}".encode("utf-8")
        digest = hashlib.sha256(material).digest()
        numeric = int.from_bytes(digest[:8], byteorder="big", signed=False)
        return numeric % self.total_slots

    @staticmethod
    def _parse_window_bounds(spec: ExperimentWindowSpec) -> tuple[datetime, datetime]:
        start_dt = parse_utc_timestamp(spec.exp_start_utc)
        end_dt = parse_utc_timestamp(spec.exp_end_utc)
        if start_dt >= end_dt:
            raise ValueError(
                f"invalid half-open window [{spec.exp_start_utc}, {spec.exp_end_utc}) for {spec.exp_key}"
            )
        return start_dt, end_dt

    @staticmethod
    def _slot_span(spec: ExperimentWindowSpec) -> tuple[int, int]:
        if not spec.arms:
            return (0, 0)
        return (min(a.slot_start for a in spec.arms), max(a.slot_end for a in spec.arms))

    def detect_window_overlaps(
        self,
        experiments: Iterable[ExperimentWindowSpec],
        include_inactive: bool = False,
    ) -> list[WindowOverlapConflict]:
        """Detect temporal + slot overlaps among experiment windows in the same layer."""
        ordered = sorted(experiments, key=lambda item: (item.layer_id, item.exp_key, item.version))
        parsed: list[tuple[ExperimentWindowSpec, datetime, datetime, int, int]] = []
        for spec in ordered:
            if not include_inactive and spec.status not in {"ACTIVE", "ROLLED_BACK"}:
                continue
            start_dt, end_dt = self._parse_window_bounds(spec)
            s_lo, s_hi = self._slot_span(spec)
            parsed.append((spec, start_dt, end_dt, s_lo, s_hi))

        conflicts: list[WindowOverlapConflict] = []
        for idx in range(len(parsed)):
            spec_a, a_start, a_end, a_slot_lo, a_slot_hi = parsed[idx]
            for jdx in range(idx + 1, len(parsed)):
                spec_b, b_start, b_end, b_slot_lo, b_slot_hi = parsed[jdx]
                if spec_a.layer_id != spec_b.layer_id:
                    continue
                # Half-open intersection: [a_start, a_end) & [b_start, b_end)
                ov_start = max(a_start, b_start)
                ov_end = min(a_end, b_end)
                if ov_start >= ov_end:
                    continue
                slot_ov_start = max(a_slot_lo, b_slot_lo)
                slot_ov_end = min(a_slot_hi, b_slot_hi)
                if slot_ov_start >= slot_ov_end:
                    continue
                conflicts.append(
                    WindowOverlapConflict(
                        layer_id=spec_a.layer_id,
                        exp_a=spec_a.exp_key,
                        exp_b=spec_b.exp_key,
                        overlap_start_utc=ov_start.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                        overlap_end_utc=ov_end.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                        slot_overlap_start=slot_ov_start,
                        slot_overlap_end=slot_ov_end,
                        reason_code=ROUTER_REASON_OVERLAP,
                    )
                )
        return conflicts

    def validate_experiments(self, experiments: Iterable[ExperimentWindowSpec]) -> list[str]:
        """Validate slot intervals, time bounds, and intra-experiment arm disjointness."""
        errors: list[str] = []
        for spec in experiments:
            try:
                self._parse_window_bounds(spec)
            except ValueError as exc:
                errors.append(str(exc))
            for arm in spec.arms:
                errors.extend(arm.validate(self.total_slots))
            sorted_arms = sorted(spec.arms, key=lambda item: (item.slot_start, item.slot_end, item.arm_id))
            for idx in range(len(sorted_arms) - 1):
                cur = sorted_arms[idx]
                nxt = sorted_arms[idx + 1]
                if cur.slot_end > nxt.slot_start:
                    errors.append(
                        f"overlapping arms {cur.arm_id} and {nxt.arm_id} inside {spec.exp_key}"
                    )
        return errors

    def route_request(
        self,
        request: RoutingRequestEnvelope,
        experiments: Iterable[ExperimentWindowSpec],
        reject_on_overlap: bool = False,
    ) -> tuple[list[RoutedCandidateArm], list[WindowOverlapConflict], str | None]:
        """Route a single blade sharpening request across all eligible experiment windows."""
        try:
            req_dt = parse_utc_timestamp(request.request_ts_utc)
        except ValueError as exc:
            return [], [], str(exc)

        norm_ts = req_dt.strftime("%Y-%m-%dT%H:%M:%SZ")
        exp_list = list(experiments)
        conflicts = self.detect_window_overlaps(exp_list)
        conflicted_keys = {c.exp_a for c in conflicts} | {c.exp_b for c in conflicts}

        unit_key = request.bucketing_key()
        slot_cache: dict[str, int] = {}
        results: list[RoutedCandidateArm] = []

        for spec in sorted(exp_list, key=lambda s: (s.layer_id, s.exp_key)):
            if spec.layer_id not in slot_cache:
                slot_cache[spec.layer_id] = self.compute_bucket_slot(spec.layer_id, unit_key)
            slot = slot_cache[spec.layer_id]

            if spec.status not in {"ACTIVE", "ROLLED_BACK"}:
                results.append(
                    RoutedCandidateArm(
                        request_id=request.request_id,
                        exp_key=spec.exp_key,
                        layer_id=spec.layer_id,
                        mutex_domain=spec.mutex_domain,
                        priority_rank=spec.priority_rank,
                        specificity_score=spec.specificity_score,
                        slot=slot,
                        arm_id=spec.control_arm,
                        strategy="inactive_fallback",
                        version=spec.version,
                        config_hash=spec.config_hash,
                        reason_code=ROUTER_REASON_INACTIVE,
                        normalized_ts_utc=norm_ts,
                        is_matched=False,
                    )
                )
                continue

            try:
                start_dt, end_dt = self._parse_window_bounds(spec)
            except ValueError:
                results.append(
                    RoutedCandidateArm(
                        request_id=request.request_id,
                        exp_key=spec.exp_key,
                        layer_id=spec.layer_id,
                        mutex_domain=spec.mutex_domain,
                        priority_rank=spec.priority_rank,
                        specificity_score=spec.specificity_score,
                        slot=slot,
                        arm_id=spec.control_arm,
                        strategy="invalid_window_fallback",
                        version=spec.version,
                        config_hash=spec.config_hash,
                        reason_code=ROUTER_REASON_INVALID_TS,
                        normalized_ts_utc=norm_ts,
                        is_matched=False,
                    )
                )
                continue

            # Half-open window [start_dt, end_dt)
            if not (start_dt <= req_dt < end_dt):
                results.append(
                    RoutedCandidateArm(
                        request_id=request.request_id,
                        exp_key=spec.exp_key,
                        layer_id=spec.layer_id,
                        mutex_domain=spec.mutex_domain,
                        priority_rank=spec.priority_rank,
                        specificity_score=spec.specificity_score,
                        slot=slot,
                        arm_id=spec.control_arm,
                        strategy="outside_window_fallback",
                        version=spec.version,
                        config_hash=spec.config_hash,
                        reason_code=ROUTER_REASON_OUTSIDE_WINDOW,
                        normalized_ts_utc=norm_ts,
                        is_matched=False,
                    )
                )
                continue

            if spec.exp_key in conflicted_keys and reject_on_overlap:
                results.append(
                    RoutedCandidateArm(
                        request_id=request.request_id,
                        exp_key=spec.exp_key,
                        layer_id=spec.layer_id,
                        mutex_domain=spec.mutex_domain,
                        priority_rank=spec.priority_rank,
                        specificity_score=spec.specificity_score,
                        slot=slot,
                        arm_id=spec.control_arm,
                        strategy="overlap_quarantine",
                        version=spec.version,
                        config_hash=spec.config_hash,
                        reason_code=ROUTER_REASON_OVERLAP,
                        normalized_ts_utc=norm_ts,
                        is_matched=False,
                    )
                )
                continue

            if spec.status == "ROLLED_BACK":
                ctrl_arm = next((a for a in spec.arms if a.arm_id == spec.control_arm), None)
                results.append(
                    RoutedCandidateArm(
                        request_id=request.request_id,
                        exp_key=spec.exp_key,
                        layer_id=spec.layer_id,
                        mutex_domain=spec.mutex_domain,
                        priority_rank=spec.priority_rank,
                        specificity_score=spec.specificity_score,
                        slot=slot,
                        arm_id=spec.control_arm,
                        strategy=ctrl_arm.strategy if ctrl_arm else "control_rollback",
                        version=spec.version,
                        config_hash=spec.config_hash,
                        reason_code="ROLLED_BACK_TO_CONTROL",
                        normalized_ts_utc=norm_ts,
                        is_matched=True,
                    )
                )
                continue

            matched_arm = next((a for a in spec.arms if a.contains_slot(slot)), None)
            if matched_arm is None:
                results.append(
                    RoutedCandidateArm(
                        request_id=request.request_id,
                        exp_key=spec.exp_key,
                        layer_id=spec.layer_id,
                        mutex_domain=spec.mutex_domain,
                        priority_rank=spec.priority_rank,
                        specificity_score=spec.specificity_score,
                        slot=slot,
                        arm_id=spec.control_arm,
                        strategy="unallocated_fallback",
                        version=spec.version,
                        config_hash=spec.config_hash,
                        reason_code=ROUTER_REASON_NO_ARM_SLOT,
                        normalized_ts_utc=norm_ts,
                        is_matched=False,
                    )
                )
                continue

            reason = ROUTER_REASON_OVERLAP if spec.exp_key in conflicted_keys else ROUTER_REASON_OK
            results.append(
                RoutedCandidateArm(
                    request_id=request.request_id,
                    exp_key=spec.exp_key,
                    layer_id=spec.layer_id,
                    mutex_domain=spec.mutex_domain,
                    priority_rank=spec.priority_rank,
                    specificity_score=spec.specificity_score,
                    slot=slot,
                    arm_id=matched_arm.arm_id,
                    strategy=matched_arm.strategy,
                    version=spec.version,
                    config_hash=spec.config_hash,
                    reason_code=reason,
                    normalized_ts_utc=norm_ts,
                    is_matched=True,
                )
            )
        return results, conflicts, None

    def route_batch(
        self,
        requests: Iterable[RoutingRequestEnvelope],
        experiments: Iterable[ExperimentWindowSpec],
        reject_on_overlap: bool = False,
    ) -> RouterBatchReport:
        """Route a batch of sharpening requests and summarize window conflicts."""
        exp_list = list(experiments)
        conflicts = tuple(self.detect_window_overlaps(exp_list))
        by_req: dict[str, tuple[RoutedCandidateArm, ...]] = {}
        invalid_reasons: dict[str, str] = {}
        matched_reqs = 0
        total_reqs = 0

        for req in requests:
            total_reqs += 1
            cands, _, err = self.route_request(req, exp_list, reject_on_overlap=reject_on_overlap)
            if err is not None:
                invalid_reasons[req.request_id] = err
                by_req[req.request_id] = ()
                continue
            by_req[req.request_id] = tuple(cands)
            if any(c.is_matched for c in cands):
                matched_reqs += 1

        return RouterBatchReport(
            total_requests=total_reqs,
            matched_requests=matched_reqs,
            rejected_requests=total_reqs - matched_reqs,
            conflicts=conflicts,
            candidates_by_request=by_req,
            invalid_reasons=invalid_reasons,
        )
