"""Data contracts for deterministic salted routing and UTC half-open window validation."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


ROUTER_REASON_OK = "ROUTED_OK"
ROUTER_REASON_OUTSIDE_WINDOW = "OUTSIDE_HALF_OPEN_WINDOW"
ROUTER_REASON_INVALID_TS = "INVALID_TIMESTAMP_TZ"
ROUTER_REASON_INACTIVE = "EXPERIMENT_NOT_ACTIVE"
ROUTER_REASON_OVERLAP = "WINDOW_OVERLAP_CONFLICT"
ROUTER_REASON_NO_ARM_SLOT = "SLOT_UNALLOCATED"


@dataclass(frozen=True)
class ArmAllocationSpec:
    """Single experiment arm traffic slot range within [0, total_slots)."""

    arm_id: str
    slot_start: int
    slot_end: int
    target_ratio: float
    strategy: str = "standard"

    def contains_slot(self, slot: int) -> bool:
        """Check half-open slot membership [slot_start, slot_end)."""
        return self.slot_start <= slot < self.slot_end

    def validate(self, total_slots: int = 10000) -> list[str]:
        """Validate slot bounds and non-negative target ratio."""
        errors: list[str] = []
        if not self.arm_id.strip():
            errors.append("arm_id must be non-empty")
        if self.slot_start < 0 or self.slot_end > total_slots or self.slot_start >= self.slot_end:
            errors.append(f"invalid half-open slot interval [{self.slot_start}, {self.slot_end}) for arm {self.arm_id}")
        if self.target_ratio < 0.0 or self.target_ratio > 1.0:
            errors.append(f"target_ratio out of [0, 1] for arm {self.arm_id}")
        return errors


@dataclass(frozen=True)
class ExperimentWindowSpec:
    """Experiment definition carrying UTC half-open window and mutex metadata."""

    exp_key: str
    layer_id: str
    mutex_domain: str
    priority_rank: int
    specificity_score: int
    status: str
    version: int
    exp_start_utc: str
    exp_end_utc: str
    control_arm: str
    arms: tuple[ArmAllocationSpec, ...]
    config_hash: str = ""

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> ExperimentWindowSpec:
        """Build ExperimentWindowSpec from dictionary configuration."""
        arms = tuple(
            ArmAllocationSpec(
                arm_id=str(item["arm_id"]),
                slot_start=int(item["slot_start"]),
                slot_end=int(item["slot_end"]),
                target_ratio=float(item.get("target_ratio", 0.5)),
                strategy=str(item.get("strategy", "standard")),
            )
            for item in raw.get("arms", ())
        )
        return cls(
            exp_key=str(raw["exp_key"]),
            layer_id=str(raw["layer_id"]),
            mutex_domain=str(raw["mutex_domain"]),
            priority_rank=int(raw.get("priority_rank", 50)),
            specificity_score=int(raw.get("specificity_score", 0)),
            status=str(raw.get("status", "ACTIVE")),
            version=int(raw.get("version", 1)),
            exp_start_utc=str(raw["exp_start_utc"]),
            exp_end_utc=str(raw["exp_end_utc"]),
            control_arm=str(raw["control_arm"]),
            arms=arms,
            config_hash=str(raw.get("config_hash", "")),
        )


@dataclass(frozen=True)
class RoutingRequestEnvelope:
    """Incoming figure skate blade sharpening technician recommendation request."""

    request_id: str
    skater_id: str
    blade_serial: str
    discipline: str
    blade_profile: str
    requested_roh_mm: float
    rocker_radius_ft: float
    ice_hardness_c: float
    request_ts_utc: str
    unit_key_mode: str = "skater_id"

    def bucketing_key(self) -> str:
        """Extract deterministic routing entity identifier."""
        if self.unit_key_mode == "blade_serial" and self.blade_serial.strip():
            return self.blade_serial.strip()
        return self.skater_id.strip() or self.request_id.strip()


@dataclass(frozen=True)
class WindowOverlapConflict:
    """Detected overlap between two experiment windows on the same layer."""

    layer_id: str
    exp_a: str
    exp_b: str
    overlap_start_utc: str
    overlap_end_utc: str
    slot_overlap_start: int
    slot_overlap_end: int
    reason_code: str = ROUTER_REASON_OVERLAP


@dataclass(frozen=True)
class RoutedCandidateArm:
    """Result of routing a request against one active experiment window."""

    request_id: str
    exp_key: str
    layer_id: str
    mutex_domain: str
    priority_rank: int
    specificity_score: int
    slot: int
    arm_id: str
    strategy: str
    version: int
    config_hash: str
    reason_code: str
    normalized_ts_utc: str
    is_matched: bool


@dataclass(frozen=True)
class RouterBatchReport:
    """Aggregate routing diagnostics across a batch of sharpening requests."""

    total_requests: int
    matched_requests: int
    rejected_requests: int
    conflicts: tuple[WindowOverlapConflict, ...] = field(default_factory=tuple)
    candidates_by_request: dict[str, tuple[RoutedCandidateArm, ...]] = field(default_factory=dict)
    invalid_reasons: dict[str, str] = field(default_factory=dict)
