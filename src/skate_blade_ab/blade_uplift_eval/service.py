"""Shifted LogSumExp/Softmax scoring, Decimal oracle verification, and CUPED uplift estimation."""

from __future__ import annotations

from decimal import Decimal, localcontext
import math
from typing import Iterable, Sequence

from .contracts import (
    CUPED_INSUFFICIENT,
    CUPED_OK,
    CUPED_ZERO_COVARIATE_VAR,
    CupedObservation,
    CupedUpliftReport,
    DecimalParityCheck,
    SOFTMAX_EMPTY,
    SOFTMAX_NON_FINITE,
    SOFTMAX_OK,
    SoftmaxScoreResult,
)


class BladeUpliftEvalService:
    """Computes overflow-safe technician probabilities and CUPED uplift statistics."""

    def __init__(self, default_temperature: float = 1.0, cuped_eps: float = 1e-9) -> None:
        if default_temperature <= 0.0 or not math.isfinite(default_temperature):
            raise ValueError("default_temperature must be finite and > 0")
        if cuped_eps <= 0.0:
            raise ValueError("cuped_eps must be positive")
        self.default_temperature = default_temperature
        self.cuped_eps = cuped_eps

    def shifted_logsumexp_softmax(
        self,
        logits: Sequence[float],
        temperature: float | None = None,
    ) -> SoftmaxScoreResult:
        """Compute shifted LogSumExp and Softmax probabilities immune to ±500 overflow/underflow."""
        temp = self.default_temperature if temperature is None else float(temperature)
        if temp <= 0.0 or not math.isfinite(temp):
            raise ValueError(f"temperature must be finite and > 0, got {temp!r}")

        if not logits:
            return SoftmaxScoreResult(
                log_sum_exp=float("-inf"),
                probabilities=(),
                entropy=0.0,
                max_shifted_logit=0.0,
                temperature=temp,
                status_code=SOFTMAX_EMPTY,
                sanitized_count=0,
            )

        scaled: list[float] = []
        sanitized_count = 0
        finite_vals = [float(v) for v in logits if math.isfinite(v)]
        fallback_min = min(finite_vals) - 50.0 if finite_vals else 0.0

        for raw in logits:
            val = float(raw)
            if math.isnan(val) or math.isinf(val):
                sanitized_count += 1
                val = fallback_min if (math.isnan(val) or val < 0.0) else (max(finite_vals) + 50.0 if finite_vals else 0.0)
            scaled.append(val / temp)

        max_s = max(scaled)
        # Sum shifted exponentials; guaranteed each term in (0, 1] so no overflow.
        exp_shifted = [math.exp(s - max_s) for s in scaled]
        sum_exp = math.fsum(exp_shifted)
        lse_scaled = max_s + math.log(sum_exp)
        probs = tuple(math.exp(s - lse_scaled) for s in scaled)

        # Re-normalize defensively to absorb last-bit rounding drift
        prob_sum = math.fsum(probs)
        if prob_sum > 0.0:
            probs = tuple(p / prob_sum for p in probs)

        entropy = 0.0
        for p in probs:
            if p > 0.0:
                entropy -= p * math.log(p)

        # Return un-temperatured effective LSE = temp * lse(z / temp) when temp != 1 or scaled LSE directly.
        # Here log_sum_exp represents LogSumExp(logits / temp) consistent with softmax = exp(logits/temp - lse).
        status = SOFTMAX_NON_FINITE if sanitized_count > 0 else SOFTMAX_OK
        return SoftmaxScoreResult(
            log_sum_exp=lse_scaled,
            probabilities=probs,
            entropy=entropy,
            max_shifted_logit=max_s,
            temperature=temp,
            status_code=status,
            sanitized_count=sanitized_count,
        )

    def decimal_oracle_logsumexp_softmax(
        self,
        logits: Sequence[float],
        temperature: float = 1.0,
        precision: int = 50,
    ) -> tuple[Decimal, tuple[Decimal, ...]]:
        """High-precision 50-digit Decimal reference implementation for LogSumExp & Softmax."""
        with localcontext() as ctx:
            ctx.prec = precision
            t_dec = Decimal(str(temperature))
            scaled = [Decimal(str(x)) / t_dec for x in logits]
            m_dec = max(scaled)
            shifted_exp = [(s - m_dec).exp() for s in scaled]
            sum_exp = sum(shifted_exp)
            lse_dec = m_dec + sum_exp.ln()
            probs_dec = tuple((s - lse_dec).exp() for s in scaled)
            return lse_dec, probs_dec

    def verify_against_decimal_oracle(
        self,
        logits: Sequence[float],
        temperature: float | None = None,
        tolerance: float = 1e-6,
    ) -> DecimalParityCheck:
        """Verify float64 shifted LogSumExp/Softmax parity against 50-digit Decimal oracle."""
        temp = self.default_temperature if temperature is None else float(temperature)
        res = self.shifted_logsumexp_softmax(logits, temperature=temp)
        if not logits:
            return DecimalParityCheck(
                max_prob_abs_error=0.0,
                lse_abs_error=0.0,
                probability_sum_error=0.0,
                passed=True,
                tolerance=tolerance,
            )

        lse_oracle, probs_oracle = self.decimal_oracle_logsumexp_softmax(logits, temperature=temp, precision=50)
        lse_err = abs(res.log_sum_exp - float(lse_oracle))
        prob_errs = [abs(p - float(po)) for p, po in zip(res.probabilities, probs_oracle)]
        max_prob_err = max(prob_errs) if prob_errs else 0.0
        sum_err = abs(math.fsum(res.probabilities) - 1.0)
        passed = (
            math.isfinite(res.log_sum_exp)
            and all(math.isfinite(p) for p in res.probabilities)
            and max_prob_err < tolerance
            and lse_err < tolerance
            and sum_err < 1e-10
        )
        return DecimalParityCheck(
            max_prob_abs_error=max_prob_err,
            lse_abs_error=lse_err,
            probability_sum_error=sum_err,
            passed=passed,
            tolerance=tolerance,
        )

    @staticmethod
    def _mean_and_var(values: Sequence[float]) -> tuple[float, float]:
        n = len(values)
        if n == 0:
            return (0.0, 0.0)
        mean_val = math.fsum(values) / float(n)
        if n == 1:
            return (mean_val, 0.0)
        sq = math.fsum((v - mean_val) * (v - mean_val) for v in values)
        return (mean_val, sq / float(n - 1))

    def compute_cuped_uplift(
        self,
        control: Iterable[CupedObservation],
        treatment: Iterable[CupedObservation],
        eps_override: float | None = None,
    ) -> CupedUpliftReport:
        """Estimate treatment uplift with CUPED pre-experiment covariate adjustment."""
        eps = self.cuped_eps if eps_override is None else eps_override
        ctrl_list = [o for o in control if math.isfinite(o.pre_x) and math.isfinite(o.post_y)]
        trt_list = [o for o in treatment if math.isfinite(o.pre_x) and math.isfinite(o.post_y)]

        if len(ctrl_list) < 2 or len(trt_list) < 2:
            c_mean = math.fsum(o.post_y for o in ctrl_list) / float(len(ctrl_list)) if ctrl_list else 0.0
            t_mean = math.fsum(o.post_y for o in trt_list) / float(len(trt_list)) if trt_list else 0.0
            return CupedUpliftReport(
                control_count=len(ctrl_list),
                treatment_count=len(trt_list),
                theta=0.0,
                raw_control_mean=c_mean,
                raw_treatment_mean=t_mean,
                raw_uplift=t_mean - c_mean,
                cuped_control_mean=c_mean,
                cuped_treatment_mean=t_mean,
                cuped_uplift=t_mean - c_mean,
                raw_se=0.0,
                cuped_se=0.0,
                variance_reduction_ratio=0.0,
                z_score=0.0,
                ci95_low=t_mean - c_mean,
                ci95_high=t_mean - c_mean,
                status_code=CUPED_INSUFFICIENT,
            )

        pooled = ctrl_list + trt_list
        pooled_x = [o.pre_x for o in pooled]
        pooled_y = [o.post_y for o in pooled]
        mean_x = math.fsum(pooled_x) / float(len(pooled))
        mean_y = math.fsum(pooled_y) / float(len(pooled))

        # Centered covariance & variance immune to large constant offsets.
        cov_xy = math.fsum((o.pre_x - mean_x) * (o.post_y - mean_y) for o in pooled) / float(len(pooled) - 1)
        var_x = math.fsum((o.pre_x - mean_x) * (o.pre_x - mean_x) for o in pooled) / float(len(pooled) - 1)

        if var_x <= eps:
            theta = 0.0
            status = CUPED_ZERO_COVARIATE_VAR
        else:
            theta = cov_xy / (var_x + eps)
            status = CUPED_OK

        ctrl_y_raw = [o.post_y for o in ctrl_list]
        trt_y_raw = [o.post_y for o in trt_list]
        ctrl_y_adj = [o.post_y - theta * (o.pre_x - mean_x) for o in ctrl_list]
        trt_y_adj = [o.post_y - theta * (o.pre_x - mean_x) for o in trt_list]

        raw_c_mean, raw_c_var = self._mean_and_var(ctrl_y_raw)
        raw_t_mean, raw_t_var = self._mean_and_var(trt_y_raw)
        adj_c_mean, adj_c_var = self._mean_and_var(ctrl_y_adj)
        adj_t_mean, adj_t_var = self._mean_and_var(trt_y_adj)

        raw_var_sum = (raw_c_var / float(len(ctrl_list))) + (raw_t_var / float(len(trt_list)))
        adj_var_sum = (adj_c_var / float(len(ctrl_list))) + (adj_t_var / float(len(trt_list)))

        raw_se = math.sqrt(max(0.0, raw_var_sum))
        cuped_se = math.sqrt(max(0.0, adj_var_sum))
        var_reduction = ((raw_var_sum - adj_var_sum) / raw_var_sum) if raw_var_sum > eps else 0.0

        raw_uplift = raw_t_mean - raw_c_mean
        cuped_uplift = adj_t_mean - adj_c_mean
        z_score = cuped_uplift / math.sqrt(adj_var_sum + eps)
        ci_half = 1.96 * cuped_se

        return CupedUpliftReport(
            control_count=len(ctrl_list),
            treatment_count=len(trt_list),
            theta=theta,
            raw_control_mean=raw_c_mean,
            raw_treatment_mean=raw_t_mean,
            raw_uplift=raw_uplift,
            cuped_control_mean=adj_c_mean,
            cuped_treatment_mean=adj_t_mean,
            cuped_uplift=cuped_uplift,
            raw_se=raw_se,
            cuped_se=cuped_se,
            variance_reduction_ratio=var_reduction,
            z_score=z_score,
            ci95_low=cuped_uplift - ci_half,
            ci95_high=cuped_uplift + ci_half,
            status_code=status,
            diagnostics={
                "pooled_mean_x": mean_x,
                "pooled_var_x": var_x,
                "cov_xy": cov_xy,
            },
        )
