"""Data contracts for edge-bite rework monitoring and circuit-breaker rollback certificates."""

from __future__ import annotations

from dataclasses import dataclass, field


VERDICT_HOLD_GREEN = "HOLD_GREEN"
VERDICT_WARN_WATCH = "WARN_WATCH"
VERDICT_TRIP_ROLLBACK = "TRIP_ROLLBACK"
VERDICT_INSUFFICIENT_VOLUME = "INSUFFICIENT_VOLUME"
VERDICT_DIRTY_QUARANTINED = "DIRTY_METRIC_QUARANTINED"


@dataclass(frozen=True)
class BreakerPolicyConfig:
    """Threshold policy for figure skate blade edge-bite rework protection."""

    min_observations: int = 40
    max_rework_rate: float = 0.065
    max_relative_uplift_rework: float = 0.35
    max_edge_levelness_mm: float = 0.08
    wilson_z: float = 1.96
    consecutive_breach_limit: int = 2

    @classmethod
    def from_dict(cls, raw: dict[str, object]) -> BreakerPolicyConfig:
        """Build BreakerPolicyConfig from policy JSON mapping."""
        return cls(
            min_observations=int(raw.get("min_observations", 40)),
            max_rework_rate=float(raw.get("max_rework_rate", 0.065)),
            max_relative_uplift_rework=float(raw.get("max_relative_uplift_rework", 0.35)),
            max_edge_levelness_mm=float(raw.get("max_edge_levelness_mm", 0.08)),
            wilson_z=float(raw.get("wilson_z", 1.96)),
            consecutive_breach_limit=int(raw.get("consecutive_breach_limit", 2)),
        )


@dataclass(frozen=True)
class ArmReworkTelemetry:
    """Observed sharpening jobs, edge-bite rework counts, and blade levelness delta."""

    arm_id: str
    total_jobs: int
    rework_count: int
    mean_edge_delta_mm: float = 0.0
    is_control: bool = False


@dataclass(frozen=True)
class TripRollbackCertificate:
    """Signed operational voucher issued when a treatment arm trips the rework breaker."""

    certificate_id: str
    exp_key: str
    tripped_arm_id: str
    rollback_to_arm: str
    observed_rework_rate: float
    control_rework_rate: float
    wilson_lower_bound: float
    relative_rework_uplift: float
    trigger_reasons: tuple[str, ...]
    config_hash: str
    issued_at_utc: str


@dataclass(frozen=True)
class BreakerVerdict:
    """Circuit-breaker evaluation output for an experiment arm."""

    exp_key: str
    arm_id: str
    status_code: str
    should_trip: bool
    rework_rate: float
    wilson_lower: float
    wilson_upper: float
    relative_uplift: float
    breach_streak: int
    quarantine_reason: str = ""
    trigger_reasons: tuple[str, ...] = field(default_factory=tuple)
    certificate: TripRollbackCertificate | None = None
    config_hash: str = ""
    cache_hit: bool = False
