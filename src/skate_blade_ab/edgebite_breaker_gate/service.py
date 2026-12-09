"""Edge-bite / rocker-skew rework circuit-breaker gate with config_hash cache."""

from __future__ import annotations

import hashlib
import json
import math
import threading
from typing import Iterable

from skate_blade_ab.blade_calibration_sheet import BladeCalibrationSheetService
from skate_blade_ab.rink_wal_store import utc_now_iso

from .contracts import (
    ArmReworkTelemetry,
    BatchAdjudicationReport,
    BladeUnitObservation,
    BladeUnitVerdict,
    BreakerPolicyConfig,
    BreakerVerdict,
    DECISION_ACTIVE,
    DECISION_REAFFIRMED,
    DECISION_REVISED,
    DECISION_VACATED,
    ReAdjudicationReport,
    TripRollbackCertificate,
    UNIT_VERDICT_HALT,
    UNIT_VERDICT_INCONCLUSIVE,
    UNIT_VERDICT_RELEASE,
    UNIT_VERDICT_WITHDRAWN,
    VERDICT_DIRTY_QUARANTINED,
    VERDICT_HOLD_GREEN,
    VERDICT_INSUFFICIENT_VOLUME,
    VERDICT_TRIP_ROLLBACK,
    VERDICT_WARN_WATCH,
)


class EdgeBiteBreakerGateService:
    """Monitors blade sharpening rework guardrails and issues rollback certificates."""

    def __init__(
        self,
        policy: BreakerPolicyConfig | None = None,
        calibration_service: BladeCalibrationSheetService | None = None,
    ) -> None:
        self._lock = threading.RLock()
        self.policy = policy or BreakerPolicyConfig()
        self.calibration = calibration_service
        self._active_config_hash: str = ""
        self._verdict_cache: dict[tuple[str, str], BreakerVerdict] = {}
        self._breach_streaks: dict[tuple[str, str], int] = {}
        self._cache_hits = 0
        self._cache_misses = 0
        self._invalidations = 0
        # decision_key -> latest BladeUnitVerdict (per-skate stop-grinding lineage)
        self._unit_decisions: dict[str, BladeUnitVerdict] = {}

    def update_policy(self, policy: BreakerPolicyConfig, new_config_hash: str = "") -> None:
        """Replace threshold policy and invalidate stale verdict cache."""
        with self._lock:
            self.policy = policy
            self.invalidate_cache(new_config_hash=new_config_hash, reason="POLICY_UPDATED")

    def invalidate_cache(self, new_config_hash: str = "", reason: str = "") -> int:
        """Clear cached breaker verdicts and streaks when experiment config_hash changes."""
        with self._lock:
            cleared = len(self._verdict_cache)
            self._verdict_cache.clear()
            self._breach_streaks.clear()
            if new_config_hash:
                self._active_config_hash = new_config_hash
            self._invalidations += 1
            return cleared

    def cache_stats(self) -> dict[str, int | str]:
        """Return cache and invalidation metrics."""
        with self._lock:
            return {
                "active_config_hash": self._active_config_hash,
                "cached_verdicts": len(self._verdict_cache),
                "cache_hits": self._cache_hits,
                "cache_misses": self._cache_misses,
                "invalidations": self._invalidations,
            }

    @staticmethod
    def wilson_interval(successes: int, total: int, z: float = 1.96) -> tuple[float, float]:
        """Compute Wilson score binomial confidence interval [lower, upper]."""
        if total <= 0:
            return (0.0, 1.0)
        p_hat = successes / float(total)
        z2 = z * z
        denom = 1.0 + z2 / float(total)
        center = (p_hat + z2 / (2.0 * total)) / denom
        margin = (z * math.sqrt((p_hat * (1.0 - p_hat) + z2 / (4.0 * total)) / float(total))) / denom
        return (max(0.0, center - margin), min(1.0, center + margin))

    @staticmethod
    def validate_telemetry(item: ArmReworkTelemetry) -> str | None:
        """Reject impossible or corrupted rework telemetry before evaluation."""
        if item.total_jobs < 0 or item.rework_count < 0:
            return f"negative counter: total_jobs={item.total_jobs}, rework_count={item.rework_count}"
        if item.rework_count > item.total_jobs:
            return f"rework_count ({item.rework_count}) exceeds total_jobs ({item.total_jobs})"
        if not math.isfinite(item.mean_edge_delta_mm) or item.mean_edge_delta_mm < 0.0:
            return f"invalid mean_edge_delta_mm={item.mean_edge_delta_mm!r}"
        return None

    @staticmethod
    def _telemetry_cache_key(
        exp_key: str,
        config_hash: str,
        treatment: ArmReworkTelemetry,
        control: ArmReworkTelemetry | None,
    ) -> tuple[str, str]:
        payload = {
            "exp_key": exp_key,
            "t": (treatment.arm_id, treatment.total_jobs, treatment.rework_count, round(treatment.mean_edge_delta_mm, 8)),
            "c": (control.arm_id, control.total_jobs, control.rework_count) if control else None,
        }
        sig = hashlib.sha256(json.dumps(payload, sort_keys=True).encode("utf-8")).hexdigest()[:24]
        return (config_hash or "default", f"{exp_key}:{treatment.arm_id}:{sig}")

    def evaluate_arm(
        self,
        exp_key: str,
        treatment: ArmReworkTelemetry,
        control: ArmReworkTelemetry | None = None,
        config_hash: str = "",
        use_cache: bool = True,
        calibration_sheet_id: str = "",
    ) -> BreakerVerdict:
        """Evaluate edge-bite rework guardrail for one treatment arm against control.

        When a calibration sheet id is supplied, the sheet must be sealed against the
        active config_hash. A stale (superseded / old-revision) sheet is rejected before
        any rollback certificate can be signed.
        """
        effective_hash = config_hash or self._active_config_hash or "unhashed"
        calibration_fingerprint = ""
        if calibration_sheet_id and self.calibration is not None:
            sheet = self.calibration.require_current_sheet(calibration_sheet_id, effective_hash)
            calibration_fingerprint = self.calibration.sheet_fingerprint(sheet)
        with self._lock:
            if self._active_config_hash and effective_hash != self._active_config_hash:
                self._verdict_cache.clear()
                self._breach_streaks.clear()
                self._active_config_hash = effective_hash
            elif not self._active_config_hash:
                self._active_config_hash = effective_hash

            cache_key = self._telemetry_cache_key(exp_key, effective_hash, treatment, control)
            if use_cache and cache_key in self._verdict_cache:
                self._cache_hits += 1
                cached = self._verdict_cache[cache_key]
                return BreakerVerdict(
                    exp_key=cached.exp_key,
                    arm_id=cached.arm_id,
                    status_code=cached.status_code,
                    should_trip=cached.should_trip,
                    rework_rate=cached.rework_rate,
                    wilson_lower=cached.wilson_lower,
                    wilson_upper=cached.wilson_upper,
                    relative_uplift=cached.relative_uplift,
                    breach_streak=cached.breach_streak,
                    quarantine_reason=cached.quarantine_reason,
                    trigger_reasons=cached.trigger_reasons,
                    certificate=cached.certificate,
                    config_hash=cached.config_hash,
                    cache_hit=True,
                )
            self._cache_misses += 1

        quarantine_err = self.validate_telemetry(treatment)
        if quarantine_err is not None:
            verdict = BreakerVerdict(
                exp_key=exp_key,
                arm_id=treatment.arm_id,
                status_code=VERDICT_DIRTY_QUARANTINED,
                should_trip=False,
                rework_rate=0.0,
                wilson_lower=0.0,
                wilson_upper=1.0,
                relative_uplift=0.0,
                breach_streak=0,
                quarantine_reason=quarantine_err,
                trigger_reasons=(VERDICT_DIRTY_QUARANTINED,),
                certificate=None,
                config_hash=effective_hash,
                cache_hit=False,
            )
            with self._lock:
                self._verdict_cache[cache_key] = verdict
            return verdict

        if control is not None:
            ctrl_err = self.validate_telemetry(control)
            if ctrl_err is not None:
                control = None

        if treatment.total_jobs < self.policy.min_observations:
            rate = (treatment.rework_count / float(treatment.total_jobs)) if treatment.total_jobs > 0 else 0.0
            w_lo, w_hi = self.wilson_interval(treatment.rework_count, treatment.total_jobs, self.policy.wilson_z)
            verdict = BreakerVerdict(
                exp_key=exp_key,
                arm_id=treatment.arm_id,
                status_code=VERDICT_INSUFFICIENT_VOLUME,
                should_trip=False,
                rework_rate=rate,
                wilson_lower=w_lo,
                wilson_upper=w_hi,
                relative_uplift=0.0,
                breach_streak=0,
                trigger_reasons=(),
                certificate=None,
                config_hash=effective_hash,
                cache_hit=False,
            )
            with self._lock:
                self._verdict_cache[cache_key] = verdict
            return verdict

        rework_rate = treatment.rework_count / float(treatment.total_jobs)
        w_lo, w_hi = self.wilson_interval(treatment.rework_count, treatment.total_jobs, self.policy.wilson_z)
        ctrl_rate = 0.0
        rel_uplift = 0.0
        if control is not None and control.total_jobs > 0:
            ctrl_rate = control.rework_count / float(control.total_jobs)
            denom = max(ctrl_rate, 1e-6)
            rel_uplift = (rework_rate - ctrl_rate) / denom

        reasons: list[str] = []
        severe_breach = False
        if w_lo > self.policy.max_rework_rate or rework_rate > self.policy.max_rework_rate * 1.5:
            reasons.append(f"REWORK_RATE_BREACH:{rework_rate:.4f}>{self.policy.max_rework_rate:.4f}")
            if rework_rate >= self.policy.max_rework_rate * 1.8:
                severe_breach = True
        if control is not None and control.total_jobs >= self.policy.min_observations:
            if rel_uplift > self.policy.max_relative_uplift_rework and w_lo > ctrl_rate:
                reasons.append(
                    f"RELATIVE_REWORK_SPIKE:{rel_uplift:.4f}>{self.policy.max_relative_uplift_rework:.4f}"
                )
                if rel_uplift >= self.policy.max_relative_uplift_rework * 2.0:
                    severe_breach = True
        if treatment.mean_edge_delta_mm > self.policy.max_edge_levelness_mm:
            reasons.append(
                f"EDGE_LEVELNESS_EXCEEDED:{treatment.mean_edge_delta_mm:.4f}>{self.policy.max_edge_levelness_mm:.4f}"
            )
            if treatment.mean_edge_delta_mm >= self.policy.max_edge_levelness_mm * 1.5:
                severe_breach = True

        streak_key = (exp_key, treatment.arm_id)
        with self._lock:
            if reasons:
                streak = self._breach_streaks.get(streak_key, 0) + 1
                self._breach_streaks[streak_key] = streak
            else:
                streak = 0
                self._breach_streaks[streak_key] = 0

        should_trip = bool(reasons) and (severe_breach or streak >= self.policy.consecutive_breach_limit)
        if should_trip:
            status = VERDICT_TRIP_ROLLBACK
            rollback_target = control.arm_id if control is not None else "control"
            issued_at = utc_now_iso()
            cert_raw = f"{exp_key}:{treatment.arm_id}:{rollback_target}:{effective_hash}:{rework_rate:.6f}"
            cert_id = "CERT-" + hashlib.sha256(cert_raw.encode("utf-8")).hexdigest()[:16].upper()
            certificate = TripRollbackCertificate(
                certificate_id=cert_id,
                exp_key=exp_key,
                tripped_arm_id=treatment.arm_id,
                rollback_to_arm=rollback_target,
                observed_rework_rate=rework_rate,
                control_rework_rate=ctrl_rate,
                wilson_lower_bound=w_lo,
                relative_rework_uplift=rel_uplift,
                trigger_reasons=tuple(reasons),
                config_hash=effective_hash,
                issued_at_utc=issued_at,
                calibration_sheet_id=calibration_sheet_id,
                calibration_fingerprint=calibration_fingerprint,
            )
        elif reasons:
            status = VERDICT_WARN_WATCH
            certificate = None
        else:
            status = VERDICT_HOLD_GREEN
            certificate = None

        verdict = BreakerVerdict(
            exp_key=exp_key,
            arm_id=treatment.arm_id,
            status_code=status,
            should_trip=should_trip,
            rework_rate=rework_rate,
            wilson_lower=w_lo,
            wilson_upper=w_hi,
            relative_uplift=rel_uplift,
            breach_streak=streak,
            trigger_reasons=tuple(reasons),
            certificate=certificate,
            config_hash=effective_hash,
            cache_hit=False,
        )
        with self._lock:
            self._verdict_cache[cache_key] = verdict
        return verdict

    def evaluate_experiment_arms(
        self,
        exp_key: str,
        observations: Iterable[ArmReworkTelemetry],
        control_arm_id: str | None = None,
        config_hash: str = "",
        use_cache: bool = True,
    ) -> list[BreakerVerdict]:
        """Evaluate all treatment arms in an experiment against the designated control arm."""
        obs_list = list(observations)
        control = next(
            (o for o in obs_list if o.is_control or (control_arm_id and o.arm_id == control_arm_id)),
            None,
        )
        verdicts: list[BreakerVerdict] = []
        for item in sorted(obs_list, key=lambda o: o.arm_id):
            if control is not None and item.arm_id == control.arm_id:
                continue
            verdicts.append(
                self.evaluate_arm(
                    exp_key=exp_key,
                    treatment=item,
                    control=control,
                    config_hash=config_hash,
                    use_cache=use_cache,
                )
            )
        return verdicts

    # ------------------------------------------------------------------
    # Per-skate stop-grinding adjudication (mixed-batch scope control)
    # ------------------------------------------------------------------

    def _make_decision_key(self, exp_key: str, obs: BladeUnitObservation, config_hash: str) -> str:
        # The decision key identifies the (experiment, skate, arm, config) scope and must stay
        # stable across measurement replacement/withdrawal so re-adjudication finds the prior
        # decision. The measurement_id is retained separately as evidence lineage.
        payload = f"{exp_key}|{obs.unit_key}|{obs.arm_id}|{config_hash}"
        return "DEC-" + hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16].upper()

    def adjudicate_unit(
        self,
        exp_key: str,
        obs: BladeUnitObservation,
        config_hash: str,
        withdrawn: bool = False,
        re_adjudicated_from: str = "",
    ) -> BladeUnitVerdict:
        """Adjudicate one skate/blade: halt confirmed edge-bite, release thin rocker jumps.

        Confirmed edge-bite evidence (``edge_bite_evidence``) can halt a unit. High-rocker
        jump-blade flags (``rocker_jump_flags``) are deliberately *not* sufficient on their
        own: a jump blade backed only by thin evidence is released or held inconclusive so an
        innocent skate does not miss the competition.
        """
        decision_key = self._make_decision_key(exp_key, obs, config_hash)
        total = max(obs.total_jobs, 0)

        if withdrawn:
            verdict = BladeUnitVerdict(
                unit_key=obs.unit_key,
                arm_id=obs.arm_id,
                status_code=UNIT_VERDICT_WITHDRAWN,
                should_halt=False,
                edge_bite_evidence=obs.edge_bite_evidence,
                rocker_jump_flags=obs.rocker_jump_flags,
                rework_rate=0.0,
                wilson_lower=0.0,
                wilson_upper=1.0,
                mean_edge_delta_mm=obs.mean_edge_delta_mm,
                decision_reasons=("MEASUREMENT_WITHDRAWN",),
                measurement_id=obs.measurement_id,
                decision_key=decision_key,
                decision_status=DECISION_VACATED,
                config_hash=config_hash,
                re_adjudicated_from=re_adjudicated_from,
                withdrawn_measurement_id=obs.measurement_id,
            )
            return verdict

        rate = (obs.rework_count / float(total)) if total > 0 else 0.0
        w_lo, w_hi = self.wilson_interval(obs.rework_count, total, self.policy.wilson_z)
        bite_rate = (obs.edge_bite_evidence / float(total)) if total > 0 else 0.0

        reasons: list[str] = []
        halt = False

        # Rule 1: insufficient evidence -> never halt an innocent jump blade.
        if total < self.policy.unit_min_observations:
            status = UNIT_VERDICT_INCONCLUSIVE
            reasons.append(f"INSUFFICIENT_OBSERVATIONS:{total}<{self.policy.unit_min_observations}")
        else:
            # Rule 2: confirmed edge-bite at material rate, strong count, or levelness breach.
            if bite_rate >= self.policy.unit_confirmed_edge_bite_rate:
                halt = True
                reasons.append(
                    f"CONFIRMED_EDGE_BITE_RATE:{bite_rate:.4f}>={self.policy.unit_confirmed_edge_bite_rate:.4f}"
                )
            if obs.edge_bite_evidence >= self.policy.unit_strong_edge_bite_count:
                halt = True
                reasons.append(
                    f"STRONG_EDGE_BITE_COUNT:{obs.edge_bite_evidence}>={self.policy.unit_strong_edge_bite_count}"
                )
            if obs.mean_edge_delta_mm > self.policy.max_edge_levelness_mm:
                halt = True
                reasons.append(
                    f"EDGE_LEVELNESS_EXCEEDED:{obs.mean_edge_delta_mm:.4f}>{self.policy.max_edge_levelness_mm:.4f}"
                )
            if halt:
                status = UNIT_VERDICT_HALT
            elif obs.rocker_jump_flags > 0 and obs.edge_bite_evidence == 0:
                # Thin-evidence high-rocker jump blade: explicitly released, not conflated.
                status = UNIT_VERDICT_RELEASE
                reasons.append("THIN_ROCKER_JUMP_EVIDENCE_RELEASED")
            elif w_lo > self.policy.max_rework_rate:
                status = UNIT_VERDICT_INCONCLUSIVE
                reasons.append("REWORK_WATCH_BELOW_HALT_BAR")
            else:
                status = UNIT_VERDICT_RELEASE
                reasons.append("NO_CONFIRMED_EDGE_BITE")

        prior_status = DECISION_ACTIVE
        if re_adjudicated_from:
            prior = self._unit_decisions.get(decision_key)
            if prior is not None and prior.should_halt and halt:
                prior_status = DECISION_REAFFIRMED
            elif prior is not None and prior.should_halt != halt:
                prior_status = DECISION_REVISED
            else:
                prior_status = DECISION_REAFFIRMED

        verdict = BladeUnitVerdict(
            unit_key=obs.unit_key,
            arm_id=obs.arm_id,
            status_code=status,
            should_halt=halt,
            edge_bite_evidence=obs.edge_bite_evidence,
            rocker_jump_flags=obs.rocker_jump_flags,
            rework_rate=rate,
            wilson_lower=w_lo,
            wilson_upper=w_hi,
            mean_edge_delta_mm=obs.mean_edge_delta_mm,
            decision_reasons=tuple(reasons),
            measurement_id=obs.measurement_id,
            decision_key=decision_key,
            decision_status=prior_status,
            config_hash=config_hash,
            re_adjudicated_from=re_adjudicated_from,
        )
        with self._lock:
            self._unit_decisions[decision_key] = verdict
            if self.calibration is not None and obs.measurement_id:
                self.calibration.record_signed_decision(obs.measurement_id, decision_key)
        return verdict

    def adjudicate_batch(
        self,
        exp_key: str,
        observations: Iterable[BladeUnitObservation],
        config_hash: str,
    ) -> BatchAdjudicationReport:
        """Adjudicate a mixed batch, returning the full per-unit decision set."""
        verdicts: list[BladeUnitVerdict] = []
        halted: list[str] = []
        released = 0
        inconclusive = 0
        withdrawn_count = 0
        total = 0
        for obs in observations:
            total += 1
            verdict = self.adjudicate_unit(exp_key, obs, config_hash=config_hash)
            verdicts.append(verdict)
            if verdict.status_code == UNIT_VERDICT_HALT:
                halted.append(verdict.unit_key)
            elif verdict.status_code == UNIT_VERDICT_RELEASE:
                released += 1
            elif verdict.status_code == UNIT_VERDICT_INCONCLUSIVE:
                inconclusive += 1
            elif verdict.status_code == UNIT_VERDICT_WITHDRAWN:
                withdrawn_count += 1
        return BatchAdjudicationReport(
            total_units=total,
            halted_count=len(halted),
            released_count=released,
            inconclusive_count=inconclusive,
            withdrawn_count=withdrawn_count,
            halted_unit_keys=tuple(halted),
            unit_verdicts=tuple(verdicts),
            config_hash=config_hash,
        )

    def adjudicate_batch_streaming(
        self,
        exp_key: str,
        observations: Iterable[BladeUnitObservation],
        config_hash: str,
        keep_verdicts: bool = False,
    ) -> BatchAdjudicationReport:
        """Single-pass streaming adjudication bounded in memory for large batches.

        Hot path for the 100k-skate workload: policy thresholds are bound to locals once,
        no per-unit dataclass or lock is taken, and only halted unit keys (plus optional
        compact verdicts) are retained. Peak memory therefore stays flat regardless of
        batch size, while wall time is well under the materialized baseline.
        """
        policy = self.policy
        min_obs = policy.unit_min_observations
        bite_rate_bar = policy.unit_confirmed_edge_bite_rate
        strong_count = policy.unit_strong_edge_bite_count
        max_levelness = policy.max_edge_levelness_mm

        halted: list[str] = []
        verdicts: list[BladeUnitVerdict] = []
        released = 0
        inconclusive = 0
        withdrawn_count = 0
        total = 0

        for obs in observations:
            total += 1
            jobs = obs.total_jobs
            bite = obs.edge_bite_evidence
            if jobs < min_obs:
                inconclusive += 1
                if keep_verdicts:
                    verdicts.append(self.adjudicate_unit(exp_key, obs, config_hash=config_hash))
                continue
            # Confirmed edge-bite at material rate / strong count / levelness breach.
            bite_rate = bite / float(jobs)
            halt = (
                bite_rate >= bite_rate_bar
                or bite >= strong_count
                or obs.mean_edge_delta_mm > max_levelness
            )
            if halt:
                halted.append(obs.unit_key)
                if keep_verdicts:
                    verdicts.append(self.adjudicate_unit(exp_key, obs, config_hash=config_hash))
            else:
                released += 1
                if keep_verdicts:
                    verdicts.append(self.adjudicate_unit(exp_key, obs, config_hash=config_hash))

        return BatchAdjudicationReport(
            total_units=total,
            halted_count=len(halted),
            released_count=released,
            inconclusive_count=inconclusive,
            withdrawn_count=withdrawn_count,
            halted_unit_keys=tuple(halted),
            unit_verdicts=tuple(verdicts),
            config_hash=config_hash,
        )

    def re_adjudicate_after_withdrawal(
        self,
        exp_key: str,
        sheet_id: str,
        withdrawn_measurement_ids: Iterable[str],
        replacement_observations: Iterable[BladeUnitObservation] | None = None,
        config_hash: str = "",
    ) -> ReAdjudicationReport:
        """Re-adjudicate every stop-grinding decision that relied on withdrawn measurements.

        Withdrawn measurements vacate their prior decisions. Affected units are re-run with
        current evidence; replacement observations (if any) supersede the withdrawn ones.
        Previously halted units are only kept halted when current evidence still confirms
        edge-bite, otherwise the decision is revised and the skate released.
        """
        if self.calibration is None:
            raise ValueError("re-adjudication requires a BladeCalibrationSheetService")
        effective_hash = config_hash or self._active_config_hash or "unhashed"
        withdrawn_ids = tuple(withdrawn_measurement_ids)

        affected_units: list[str] = []
        vacated: list[str] = []
        # Snapshot the original halt outcome before vacating, so re-adjudication can tell
        # a reaffirmed halt apart from a revised release.
        prior_halt_by_unit: dict[str, bool] = {}
        for measurement_id in withdrawn_ids:
            for decision_key in self.calibration.decisions_relying_on(measurement_id):
                prior = self._unit_decisions.get(decision_key)
                if prior is None:
                    continue
                vacated.append(decision_key)
                if prior.unit_key not in affected_units:
                    affected_units.append(prior.unit_key)
                    prior_halt_by_unit[prior.unit_key] = prior.should_halt
                # Vacate the prior decision on record.
                with self._lock:
                    self._unit_decisions[decision_key] = BladeUnitVerdict(
                        unit_key=prior.unit_key,
                        arm_id=prior.arm_id,
                        status_code=UNIT_VERDICT_WITHDRAWN,
                        should_halt=False,
                        edge_bite_evidence=prior.edge_bite_evidence,
                        rocker_jump_flags=prior.rocker_jump_flags,
                        rework_rate=prior.rework_rate,
                        wilson_lower=prior.wilson_lower,
                        wilson_upper=prior.wilson_upper,
                        mean_edge_delta_mm=prior.mean_edge_delta_mm,
                        decision_reasons=("MEASUREMENT_WITHDRAWN",),
                        measurement_id=measurement_id,
                        decision_key=decision_key,
                        decision_status=DECISION_VACATED,
                        config_hash=effective_hash,
                        withdrawn_measurement_id=measurement_id,
                    )

        replacements = {obs.unit_key: obs for obs in (replacement_observations or [])}
        new_verdicts: list[BladeUnitVerdict] = []
        reaffirmed: list[str] = []
        revised: list[str] = []
        halted: list[str] = []
        released: list[str] = []

        sheet = self.calibration.get_sheet(sheet_id)
        active_records = self.calibration.active_measurements(sheet_id) if sheet is not None else ()
        active_by_unit = {rec.unit_key: rec for rec in active_records}

        for unit_key in affected_units:
            if unit_key in replacements:
                obs = replacements[unit_key]
                verdict = self.adjudicate_unit(
                    exp_key, obs, config_hash=effective_hash, re_adjudicated_from="WITHDRAWN_MEASUREMENT"
                )
            elif unit_key in active_by_unit:
                rec = active_by_unit[unit_key]
                series = self.calibration.normalize_measurement(rec)
                mean_delta = sum(n.normalized_mm for n in series) / len(series) if series else 0.0
                obs = BladeUnitObservation(
                    unit_key=rec.unit_key,
                    arm_id=rec.arm_id,
                    total_jobs=len(series),
                    edge_bite_evidence=0,
                    rocker_jump_flags=0,
                    rework_count=0,
                    mean_edge_delta_mm=mean_delta,
                    measurement_id=rec.measurement_id,
                )
                verdict = self.adjudicate_unit(
                    exp_key, obs, config_hash=effective_hash, re_adjudicated_from="WITHDRAWN_MEASUREMENT"
                )
            else:
                continue
            new_verdicts.append(verdict)
            was_halted = prior_halt_by_unit.get(verdict.unit_key, False)
            if was_halted and verdict.should_halt:
                new_status = DECISION_REAFFIRMED
                reaffirmed.append(verdict.decision_key)
            elif was_halted != verdict.should_halt:
                new_status = DECISION_REVISED
                revised.append(verdict.decision_key)
            else:
                new_status = DECISION_REAFFIRMED
            # Reflect the re-adjudication lifecycle status on the stored verdict.
            refreshed = BladeUnitVerdict(
                unit_key=verdict.unit_key,
                arm_id=verdict.arm_id,
                status_code=verdict.status_code,
                should_halt=verdict.should_halt,
                edge_bite_evidence=verdict.edge_bite_evidence,
                rocker_jump_flags=verdict.rocker_jump_flags,
                rework_rate=verdict.rework_rate,
                wilson_lower=verdict.wilson_lower,
                wilson_upper=verdict.wilson_upper,
                mean_edge_delta_mm=verdict.mean_edge_delta_mm,
                decision_reasons=verdict.decision_reasons,
                measurement_id=verdict.measurement_id,
                decision_key=verdict.decision_key,
                decision_status=new_status,
                config_hash=verdict.config_hash,
                re_adjudicated_from=verdict.re_adjudicated_from,
                withdrawn_measurement_id=verdict.withdrawn_measurement_id,
            )
            new_verdicts[-1] = refreshed
            with self._lock:
                self._unit_decisions[verdict.decision_key] = refreshed
            if refreshed.should_halt:
                halted.append(verdict.unit_key)
            else:
                released.append(verdict.unit_key)

        return ReAdjudicationReport(
            sheet_id=sheet_id,
            withdrawn_measurement_ids=withdrawn_ids,
            affected_unit_keys=tuple(affected_units),
            vacated_decisions=tuple(vacated),
            reaffirmed_decisions=tuple(reaffirmed),
            revised_decisions=tuple(revised),
            unit_verdicts=tuple(new_verdicts),
            halted_unit_keys=tuple(halted),
            released_unit_keys=tuple(released),
        )

    def unit_decision_snapshot(self) -> dict[str, BladeUnitVerdict]:
        """Return a copy of the current per-unit decision registry."""
        with self._lock:
            return dict(self._unit_decisions)
