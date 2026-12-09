"""Data contracts for Chi-square SRM detection and Welford blade edge-levelness monitoring."""

from __future__ import annotations

from dataclasses import dataclass, field


SRM_STATUS_BALANCED = "SRM_BALANCED"
SRM_STATUS_MISMATCH = "SRM_DETECTED"
SRM_STATUS_INVALID = "SRM_INVALID_INPUT"

WELFORD_STATUS_STABLE = "EDGE_VARIANCE_STABLE"
WELFORD_STATUS_ZERO_VAR = "ZERO_VARIANCE_DEGENERATE"
WELFORD_STATUS_EMPTY = "EMPTY_OBSERVATIONS"
WELFORD_STATUS_NON_FINITE = "NON_FINITE_READING_FILTERED"


@dataclass(frozen=True)
class ArmTrafficCount:
    """Observed vs expected traffic allocation for one experiment arm."""

    arm_id: str
    observed_count: int
    expected_ratio: float


@dataclass(frozen=True)
class SrmProbeResult:
    """Chi-square Sample Ratio Mismatch diagnostic output."""

    exp_key: str
    total_observed: int
    degrees_of_freedom: int
    chi2_statistic: float
    p_value: float
    alpha: float
    srm_detected: bool
    status_code: str
    arm_deviations: dict[str, dict[str, float]] = field(default_factory=dict)


@dataclass
class WelfordAccumulatorState:
    """Mutable single-pass Welford statistics state for online streaming."""

    count: int = 0
    mean: float = 0.0
    m2: float = 0.0
    min_value: float | None = None
    max_value: float | None = None
    filtered_non_finite: int = 0

    def variance(self, ddof: int = 1) -> float:
        """Return unbiased or population variance safely without catastrophic cancellation."""
        if self.count <= ddof:
            return 0.0
        return max(0.0, self.m2 / float(self.count - ddof))

    def std_dev(self, ddof: int = 1, eps: float = 1e-9) -> float:
        """Return numerically stabilized standard deviation with eps inside sqrt."""
        var = self.variance(ddof=ddof)
        return (var + eps) ** 0.5


@dataclass(frozen=True)
class EdgeLevelnessReport:
    """Welford statistical summary and standardized z-scores for blade edge levelness."""

    arm_id: str
    sample_count: int
    filtered_count: int
    mean_mm: float
    variance_mm2: float
    raw_std_mm: float
    stabilized_std_mm: float
    min_mm: float | None
    max_mm: float | None
    normalized_z_scores: tuple[float, ...]
    status_code: str


@dataclass(frozen=True)
class RockerProbeReport:
    """Combined SRM and edge-levelness monitoring verdict for an experiment."""

    exp_key: str
    srm_result: SrmProbeResult
    edge_reports: dict[str, EdgeLevelnessReport]
    overall_healthy: bool
    warnings: tuple[str, ...] = field(default_factory=tuple)
