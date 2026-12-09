"""Data contracts and optimistic locking errors for skate_exp_registry."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Protocol


STATUS_ACTIVE = "ACTIVE"
STATUS_PAUSED = "PAUSED"
STATUS_ROLLED_BACK = "ROLLED_BACK"
STATUS_DRAFT = "DRAFT"

REASON_PUBLISHED = "EXPERIMENT_PUBLISHED"
REASON_BREAKER_TRIP = "EDGEBITE_BREAKER_TRIP"
REASON_MANUAL_ROLLBACK = "MANUAL_CONTROL_ROLLBACK"


class StaleVersionConflictError(RuntimeError):
    """Raised when optimistic lock expected_version does not match stored version."""

    def __init__(self, exp_key: str, expected_version: int, actual_version: int) -> None:
        self.exp_key = exp_key
        self.expected_version = expected_version
        self.actual_version = actual_version
        super().__init__(
            f"STALE_VERSION_CONFLICT for {exp_key}: expected version {expected_version}, actual {actual_version}"
        )


class CacheInvalidationTarget(Protocol):
    """Public invalidation contract satisfied by mutex, breaker, and ledger services."""

    def invalidate_cache(self, new_config_hash: str = "", reason: str = "") -> int:
        """Invalidate local cached state when registry config_hash rotates."""
        ...


@dataclass(frozen=True)
class ExperimentRecord:
    """Persisted experiment version state stored in SQLite WAL."""

    exp_key: str
    layer_id: str
    mutex_domain: str
    priority_rank: int
    specificity_score: int
    status: str
    version: int
    config_hash: str
    control_arm: str
    exp_start_utc: str
    exp_end_utc: str
    arms: tuple[dict[str, Any], ...]
    updated_at_utc: str


@dataclass(frozen=True)
class ConfigInvalidationEvent:
    """Config hash rotation event persisted and broadcast to cache targets."""

    exp_key: str
    old_config_hash: str
    new_config_hash: str
    trigger_reason: str
    new_version: int
    emitted_at_utc: str
    notified_targets: tuple[str, ...] = field(default_factory=tuple)


@dataclass(frozen=True)
class RegistryMutationResult:
    """Outcome of an optimistic-locked publish, trip, or rollback transaction."""

    experiment: ExperimentRecord
    global_config_hash: str
    invalidation_event: ConfigInvalidationEvent
    cleared_cache_entries: dict[str, int] = field(default_factory=dict)
