"""Data contracts for Helmholtz free-energy OOD rejection and safe ranking evaluation."""

from __future__ import annotations

from dataclasses import dataclass, field


OOD_STATUS_IN_DIST = "IN_DISTRIBUTION"
OOD_STATUS_REJECTED = "OOD_REJECTED"
OOD_STATUS_EMPTY = "OOD_EMPTY_LOGITS"

EVAL_STATUS_OK = "EVAL_OK"
EVAL_STATUS_EMPTY_ARM = "EMPTY_ARM"
EVAL_STATUS_ZERO_POSITIVES = "ZERO_POSITIVE_LABELS"
EVAL_STATUS_NO_PRED_POS = "NO_PREDICTED_POSITIVES"


@dataclass(frozen=True)
class OodDetectionResult:
    """Helmholtz free-energy out-of-distribution rejection decision."""

    sample_id: str
    free_energy: float
    energy_threshold: float
    temperature: float
    top_confidence: float
    probabilities: tuple[float, ...]
    is_ood: bool
    status_code: str
    rejection_reason: str = ""


@dataclass(frozen=True)
class CalibrationSummary:
    """Temperature-scaled Expected Calibration Error comparison."""

    sample_count: int
    num_bins: int
    raw_ece: float
    calibrated_ece: float
    temperature: float
    ece_improved: bool


@dataclass(frozen=True)
class ArmRankingBucketResult:
    """Safe offline ranking and classification metrics for a single experiment arm."""

    arm_id: str
    sample_count: int
    positive_count: int
    predicted_positive_count: int
    precision_at_k: float
    recall_at_k: float
    f1_score: float
    pr_auc: float
    ndcg_at_k: float
    status_code: str


@dataclass(frozen=True)
class MultiArmEvaluationReport:
    """Aggregated evaluation across all experiment arms including degenerate buckets."""

    total_arms: int
    valid_arms: int
    empty_arm_count: int
    zero_positive_arm_count: int
    macro_f1: float
    macro_pr_auc: float
    macro_ndcg: float
    micro_f1: float
    arm_results: dict[str, ArmRankingBucketResult] = field(default_factory=dict)
    status_codes_by_arm: dict[str, str] = field(default_factory=dict)
