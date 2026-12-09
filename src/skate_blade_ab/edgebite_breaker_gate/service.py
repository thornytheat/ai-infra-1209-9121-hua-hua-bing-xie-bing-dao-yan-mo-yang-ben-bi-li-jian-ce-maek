"""Edge-bite / rocker-skew rework circuit-breaker gate with config_hash cache."""

from __future__ import annotations

import hashlib
import json
import math
import threading
from typing import Iterable

from skate_blade_ab.rink_wal_store import utc_now_iso

from .contracts import (
    ArmReworkTelemetry,
    BreakerPolicyConfig,
    BreakerVerdict,
    TripRollbackCertificate,
    VERDICT_DIRTY_QUARANTINED,
    VERDICT_HOLD_GREEN,
    VERDICT_INSUFFICIENT_VOLUME,
    VERDICT_TRIP_ROLLBACK,
    VERDICT_WARN_WATCH,
)


class EdgeBiteBreakerGateService:
    """Monitors blade sharpening rework guardrails and issues rollback certificates."""

    def __init__(self, policy: BreakerPolicyConfig | None = None) -> None:
        self._lock = threading.RLock()
        self.policy = policy or BreakerPolicyConfig()
        self._active_config_hash: str = ""
        self._verdict_cache: dict[tuple[str, str], BreakerVerdict] = {}
        self._breach_streaks: dict[tuple[str, str], int] = {}
        self._cache_hits = 0
        self._cache_misses = 0
        self._invalidations = 0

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
    ) -> BreakerVerdict:
        """Evaluate edge-bite rework guardrail for one treatment arm against control."""
        effective_hash = config_hash or self._active_config_hash or "unhashed"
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
