"""Data contracts for edge-bite rework monitoring and circuit-breaker rollback certificates."""

from __future__ import annotations

from dataclasses import dataclass, field


VERDICT_HOLD_GREEN = "HOLD_GREEN"
VERDICT_WARN_WATCH = "WARN_WATCH"
VERDICT_TRIP_ROLLBACK = "TRIP_ROLLBACK"
VERDICT_INSUFFICIENT_VOLUME = "INSUFFICIENT_VOLUME"
VERDICT_DIRTY_QUARANTINED = "DIRTY_METRIC_QUARANTINED"

# Per-skate / per-blade stop-grinding adjudication statuses.
UNIT_VERDICT_HALT = "HALT_GRIND"
UNIT_VERDICT_RELEASE = "RELEASE_TO_COMPETE"
UNIT_VERDICT_INCONCLUSIVE = "INCONCLUSIVE_WATCH"
UNIT_VERDICT_WITHDRAWN = "MEASUREMENT_WITHDRAWN"

# Decision lifecycle statuses used when withdrawn measurements force re-adjudication.
DECISION_ACTIVE = "DECISION_ACTIVE"
DECISION_VACATED = "DECISION_VACATED"
DECISION_REAFFIRMED = "DECISION_REAFFIRMED"
DECISION_REVISED = "DECISION_REVISED"


@dataclass(frozen=True)
class BreakerPolicyConfig:
    """Threshold policy for figure skate blade edge-bite rework protection."""

    min_observations: int = 40
    max_rework_rate: float = 0.065
    max_relative_uplift_rework: float = 0.35
    max_edge_levelness_mm: float = 0.08
    wilson_z: float = 1.96
    consecutive_breach_limit: int = 2
    # Per-skate stop-grinding adjudication thresholds.
    unit_min_observations: int = 8
    unit_confirmed_edge_bite_rate: float = 0.25
    unit_strong_edge_bite_count: int = 3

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
            unit_min_observations=int(raw.get("unit_min_observations", 8)),
            unit_confirmed_edge_bite_rate=float(raw.get("unit_confirmed_edge_bite_rate", 0.25)),
            unit_strong_edge_bite_count=int(raw.get("unit_strong_edge_bite_count", 3)),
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
    calibration_sheet_id: str = ""
    calibration_fingerprint: str = ""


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


@dataclass(frozen=True)
class BladeUnitObservation:
    """Per-skate/per-blade evidence package consumed by the stop-grinding adjudicator.

    ``edge_bite_evidence`` counts confirmed edge-bite (啃冰) defects, while
    ``rocker_jump_flags`` counts high-rocker jump-blade (高弧跳刀) signals whose
    evidence is thin and must not be conflated with confirmed edge bites.
    """

    unit_key: str
    arm_id: str
    total_jobs: int
    edge_bite_evidence: int = 0
    rocker_jump_flags: int = 0
    rework_count: int = 0
    mean_edge_delta_mm: float = 0.0
    measurement_id: str = ""
    is_control: bool = False


@dataclass(frozen=True)
class BladeUnitVerdict:
    """Deterministic per-skate stop-grinding decision with full evidence lineage."""

    unit_key: str
    arm_id: str
    status_code: str
    should_halt: bool
    edge_bite_evidence: int
    rocker_jump_flags: int
    rework_rate: float
    wilson_lower: float
    wilson_upper: float
    mean_edge_delta_mm: float
    decision_reasons: tuple[str, ...] = field(default_factory=tuple)
    measurement_id: str = ""
    decision_key: str = ""
    decision_status: str = DECISION_ACTIVE
    config_hash: str = ""
    re_adjudicated_from: str = ""
    withdrawn_measurement_id: str = ""


@dataclass(frozen=True)
class ReAdjudicationReport:
    """Outcome of re-running stop-grinding decisions after measurement withdrawal."""

    sheet_id: str
    withdrawn_measurement_ids: tuple[str, ...]
    affected_unit_keys: tuple[str, ...]
    vacated_decisions: tuple[str, ...]
    reaffirmed_decisions: tuple[str, ...]
    revised_decisions: tuple[str, ...]
    unit_verdicts: tuple[BladeUnitVerdict, ...]
    halted_unit_keys: tuple[str, ...]
    released_unit_keys: tuple[str, ...]


@dataclass(frozen=True)
class BatchAdjudicationReport:
    """Streaming aggregate over a large mixed batch of per-skate observations."""

    total_units: int
    halted_count: int
    released_count: int
    inconclusive_count: int
    withdrawn_count: int
    halted_unit_keys: tuple[str, ...]
    unit_verdicts: tuple[BladeUnitVerdict, ...]
    config_hash: str
