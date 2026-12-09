"""Data contracts for shifted LogSumExp/Softmax scoring and CUPED uplift estimation."""

from __future__ import annotations

from dataclasses import dataclass, field


SOFTMAX_OK = "SOFTMAX_OK"
SOFTMAX_EMPTY = "EMPTY_LOGITS"
SOFTMAX_NON_FINITE = "NON_FINITE_LOGITS_SANITIZED"

CUPED_OK = "CUPED_OK"
CUPED_INSUFFICIENT = "CUPED_INSUFFICIENT_SAMPLES"
CUPED_ZERO_COVARIATE_VAR = "CUPED_ZERO_COVARIATE_VARIANCE"


@dataclass(frozen=True)
class SoftmaxScoreResult:
    """Output of shifted LogSumExp and temperature-scaled Softmax scoring."""

    log_sum_exp: float
    probabilities: tuple[float, ...]
    entropy: float
    max_shifted_logit: float
    temperature: float
    status_code: str
    sanitized_count: int = 0


@dataclass(frozen=True)
class DecimalParityCheck:
    """Comparison of float64 shifted LogSumExp/Softmax against 50-digit Decimal oracle."""

    max_prob_abs_error: float
    lse_abs_error: float
    probability_sum_error: float
    passed: bool
    tolerance: float


@dataclass(frozen=True)
class CupedObservation:
    """Pre-experiment covariate and post-experiment blade quality outcome pair."""

    pre_x: float
    post_y: float
    unit_id: str = ""


@dataclass(frozen=True)
class CupedUpliftReport:
    """Variance-reduced treatment uplift report computed via CUPED."""

    control_count: int
    treatment_count: int
    theta: float
    raw_control_mean: float
    raw_treatment_mean: float
    raw_uplift: float
    cuped_control_mean: float
    cuped_treatment_mean: float
    cuped_uplift: float
    raw_se: float
    cuped_se: float
    variance_reduction_ratio: float
    z_score: float
    ci95_low: float
    ci95_high: float
    status_code: str
    diagnostics: dict[str, float] = field(default_factory=dict)
