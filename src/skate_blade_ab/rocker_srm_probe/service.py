"""Chi-square Sample Ratio Mismatch and Welford online variance monitoring service."""

from __future__ import annotations

import math
from typing import Iterable

from .contracts import (
    ArmTrafficCount,
    EdgeLevelnessReport,
    RockerProbeReport,
    SRM_STATUS_BALANCED,
    SRM_STATUS_INVALID,
    SRM_STATUS_MISMATCH,
    SrmProbeResult,
    WELFORD_STATUS_EMPTY,
    WELFORD_STATUS_NON_FINITE,
    WELFORD_STATUS_STABLE,
    WELFORD_STATUS_ZERO_VAR,
    WelfordAccumulatorState,
)


def _gamma_p_series(a: float, x: float) -> float:
    """Lower incomplete gamma P(a, x) via power series for x < a + 1."""
    if x <= 0.0:
        return 0.0
    gln = math.lgamma(a)
    ap = a
    term = 1.0 / a
    total = term
    for _ in range(300):
        ap += 1.0
        term *= x / ap
        total += term
        if abs(term) <= abs(total) * 1e-14:
            break
    return min(1.0, max(0.0, total * math.exp(-x + a * math.log(x) - gln)))


def _gamma_q_cf(a: float, x: float) -> float:
    """Upper incomplete gamma Q(a, x) via modified Lentz continued fraction for x >= a + 1."""
    gln = math.lgamma(a)
    tiny = 1e-30
    b = x + 1.0 - a
    c = 1.0 / tiny
    d = 1.0 / b if abs(b) > tiny else 1.0 / tiny
    h = d
    for i in range(1, 300):
        an = -i * (i - a)
        b += 2.0
        d = an * d + b
        if abs(d) < tiny:
            d = tiny
        c = b + an / c
        if abs(c) < tiny:
            c = tiny
        d = 1.0 / d
        delta = d * c
        h *= delta
        if abs(delta - 1.0) < 1e-14:
            break
    return min(1.0, max(0.0, math.exp(-x + a * math.log(x) - gln) * h))


def chi2_survival_p_value(chi2_stat: float, df: int) -> float:
    """Compute exact upper-tail p-value P(Chi2_df >= chi2_stat) in pure stdlib math."""
    if df <= 0:
        return 1.0
    if chi2_stat <= 0.0:
        return 1.0
    a = 0.5 * df
    x = 0.5 * chi2_stat
    if x < a + 1.0:
        return min(1.0, max(0.0, 1.0 - _gamma_p_series(a, x)))
    return _gamma_q_cf(a, x)


class RockerSrmProbeService:
    """Monitors assignment traffic balance (SRM) and blade edge-levelness stability."""

    def __init__(self, srm_alpha: float = 0.001, welford_eps: float = 1e-9) -> None:
        if not (0.0 < srm_alpha < 1.0):
            raise ValueError("srm_alpha must lie in (0, 1)")
        if welford_eps <= 0.0:
            raise ValueError("welford_eps must be positive")
        self.srm_alpha = srm_alpha
        self.welford_eps = welford_eps

    def check_srm(
        self,
        exp_key: str,
        arm_counts: Iterable[ArmTrafficCount],
        alpha_override: float | None = None,
    ) -> SrmProbeResult:
        """Run Pearson Chi-square goodness-of-fit test for sample ratio mismatch."""
        alpha = self.srm_alpha if alpha_override is None else alpha_override
        arms = sorted(arm_counts, key=lambda item: item.arm_id)
        if len(arms) < 2:
            return SrmProbeResult(
                exp_key=exp_key,
                total_observed=sum(max(0, a.observed_count) for a in arms),
                degrees_of_freedom=0,
                chi2_statistic=0.0,
                p_value=1.0,
                alpha=alpha,
                srm_detected=False,
                status_code=SRM_STATUS_INVALID,
                arm_deviations={},
            )

        if any(a.observed_count < 0 or a.expected_ratio <= 0.0 for a in arms):
            return SrmProbeResult(
                exp_key=exp_key,
                total_observed=sum(max(0, a.observed_count) for a in arms),
                degrees_of_freedom=max(0, len(arms) - 1),
                chi2_statistic=0.0,
                p_value=1.0,
                alpha=alpha,
                srm_detected=False,
                status_code=SRM_STATUS_INVALID,
                arm_deviations={},
            )

        total_observed = sum(a.observed_count for a in arms)
        ratio_sum = sum(a.expected_ratio for a in arms)
        if total_observed == 0 or ratio_sum <= 0.0:
            return SrmProbeResult(
                exp_key=exp_key,
                total_observed=total_observed,
                degrees_of_freedom=len(arms) - 1,
                chi2_statistic=0.0,
                p_value=1.0,
                alpha=alpha,
                srm_detected=False,
                status_code=SRM_STATUS_INVALID,
                arm_deviations={},
            )

        chi2_stat = 0.0
        deviations: dict[str, dict[str, float]] = {}
        for arm in arms:
            norm_ratio = arm.expected_ratio / ratio_sum
            expected_count = total_observed * norm_ratio
            diff = arm.observed_count - expected_count
            contrib = (diff * diff) / expected_count
            chi2_stat += contrib
            deviations[arm.arm_id] = {
                "observed": float(arm.observed_count),
                "expected": round(expected_count, 4),
                "observed_share": round(arm.observed_count / total_observed, 6),
                "expected_share": round(norm_ratio, 6),
                "chi2_contribution": round(contrib, 6),
            }

        df = len(arms) - 1
        p_val = chi2_survival_p_value(chi2_stat, df)
        detected = p_val < alpha
        return SrmProbeResult(
            exp_key=exp_key,
            total_observed=total_observed,
            degrees_of_freedom=df,
            chi2_statistic=chi2_stat,
            p_value=p_val,
            alpha=alpha,
            srm_detected=detected,
            status_code=SRM_STATUS_MISMATCH if detected else SRM_STATUS_BALANCED,
            arm_deviations=deviations,
        )

    def create_accumulator(self) -> WelfordAccumulatorState:
        """Initialize an empty single-pass Welford streaming state."""
        return WelfordAccumulatorState()

    def update_welford(self, state: WelfordAccumulatorState, value: float) -> None:
        """Ingest one metric sample into Welford state, filtering non-finite inputs."""
        if not math.isfinite(value):
            state.filtered_non_finite += 1
            return
        state.count += 1
        delta = value - state.mean
        state.mean += delta / float(state.count)
        delta2 = value - state.mean
        state.m2 += delta * delta2
        if state.min_value is None or value < state.min_value:
            state.min_value = value
        if state.max_value is None or value > state.max_value:
            state.max_value = value

    def merge_welford(
        self,
        left: WelfordAccumulatorState,
        right: WelfordAccumulatorState,
    ) -> WelfordAccumulatorState:
        """Merge two parallel Welford accumulators without losing offset precision."""
        merged = WelfordAccumulatorState(
            filtered_non_finite=left.filtered_non_finite + right.filtered_non_finite
        )
        if left.count == 0 and right.count == 0:
            return merged
        if left.count == 0:
            merged.count = right.count
            merged.mean = right.mean
            merged.m2 = right.m2
            merged.min_value = right.min_value
            merged.max_value = right.max_value
            return merged
        if right.count == 0:
            merged.count = left.count
            merged.mean = left.mean
            merged.m2 = left.m2
            merged.min_value = left.min_value
            merged.max_value = left.max_value
            return merged

        total = left.count + right.count
        delta = right.mean - left.mean
        merged.count = total
        merged.mean = left.mean + delta * (right.count / float(total))
        merged.m2 = left.m2 + right.m2 + (delta * delta) * (left.count * right.count / float(total))
        merged.min_value = min(left.min_value, right.min_value) if left.min_value is not None and right.min_value is not None else (left.min_value or right.min_value)
        merged.max_value = max(left.max_value, right.max_value) if left.max_value is not None and right.max_value is not None else (left.max_value or right.max_value)
        return merged

    def analyze_edge_levelness(
        self,
        arm_id: str,
        readings_mm: Iterable[float],
        eps_override: float | None = None,
    ) -> EdgeLevelnessReport:
        """Compute Welford mean/variance and zero-variance-safe standardized z-scores."""
        eps = self.welford_eps if eps_override is None else eps_override
        raw_values = list(readings_mm)
        state = self.create_accumulator()
        finite_values: list[float] = []
        for val in raw_values:
            if math.isfinite(val):
                finite_values.append(float(val))
            self.update_welford(state, float(val))

        if state.count == 0:
            return EdgeLevelnessReport(
                arm_id=arm_id,
                sample_count=0,
                filtered_count=state.filtered_non_finite,
                mean_mm=0.0,
                variance_mm2=0.0,
                raw_std_mm=0.0,
                stabilized_std_mm=eps ** 0.5,
                min_mm=None,
                max_mm=None,
                normalized_z_scores=(),
                status_code=WELFORD_STATUS_EMPTY,
            )

        ddof = 1 if state.count > 1 else 0
        var = state.variance(ddof=ddof)
        raw_std = math.sqrt(var)
        stab_std = math.sqrt(var + eps)
        z_scores = tuple((x - state.mean) / stab_std for x in finite_values)

        if var <= 1e-18:
            status = WELFORD_STATUS_ZERO_VAR
        elif state.filtered_non_finite > 0:
            status = WELFORD_STATUS_NON_FINITE
        else:
            status = WELFORD_STATUS_STABLE

        return EdgeLevelnessReport(
            arm_id=arm_id,
            sample_count=state.count,
            filtered_count=state.filtered_non_finite,
            mean_mm=state.mean,
            variance_mm2=var,
            raw_std_mm=raw_std,
            stabilized_std_mm=stab_std,
            min_mm=state.min_value,
            max_mm=state.max_value,
            normalized_z_scores=z_scores,
            status_code=status,
        )

    def probe_experiment(
        self,
        exp_key: str,
        arm_counts: Iterable[ArmTrafficCount],
        edge_readings_by_arm: dict[str, Iterable[float]],
    ) -> RockerProbeReport:
        """Run integrated SRM traffic check and Welford edge-levelness stability diagnostics."""
        srm_result = self.check_srm(exp_key, arm_counts)
        edge_reports: dict[str, EdgeLevelnessReport] = {}
        warnings: list[str] = []

        if srm_result.srm_detected:
            warnings.append(
                f"SRM detected for {exp_key}: chi2={srm_result.chi2_statistic:.4f}, p={srm_result.p_value:.6g}"
            )
        elif srm_result.status_code == SRM_STATUS_INVALID:
            warnings.append(f"SRM probe received invalid/insufficient arm counts for {exp_key}")

        for arm_id in sorted(edge_readings_by_arm):
            rep = self.analyze_edge_levelness(arm_id, edge_readings_by_arm[arm_id])
            edge_reports[arm_id] = rep
            if rep.status_code == WELFORD_STATUS_ZERO_VAR:
                warnings.append(f"Arm {arm_id} edge-levelness readings have zero variance")
            elif rep.status_code == WELFORD_STATUS_NON_FINITE:
                warnings.append(f"Arm {arm_id} filtered {rep.filtered_count} non-finite readings")

        healthy = (
            not srm_result.srm_detected
            and srm_result.status_code == SRM_STATUS_BALANCED
        )
        return RockerProbeReport(
            exp_key=exp_key,
            srm_result=srm_result,
            edge_reports=edge_reports,
            overall_healthy=healthy,
            warnings=tuple(warnings),
        )
