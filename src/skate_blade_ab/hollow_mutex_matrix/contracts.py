"""Data contracts for order-invariant mutual-exclusion and orthogonal layer arbitration."""

from __future__ import annotations

from dataclasses import dataclass, field


SUPPRESS_MUTEX_PREEMPTED = "MUTEX_DOMAIN_PREEMPTED"
SUPPRESS_DUPLICATE_LAYER = "LAYER_HIGHER_PRIORITY_WON"
SUPPRESS_INELIGIBLE = "CANDIDATE_NOT_ELIGIBLE"
ACCEPT_ORTHOGONAL = "ORTHOGONAL_COEXIST"
ACCEPT_PRIMARY_DOMAIN_WINNER = "PRIMARY_DOMAIN_WINNER"


@dataclass(frozen=True)
class MutexDomainPolicy:
    """Policy governing a mutual-exclusion domain across blade sharpening layers."""

    mutex_domain: str
    max_active_experiments: int = 1
    allow_orthogonal_coexist: bool = True
    tie_breaker_mode: str = "LEXICOGRAPHIC_ASC"

    def validate(self) -> None:
        """Ensure domain policy constraints are coherent."""
        if not self.mutex_domain.strip():
            raise ValueError("mutex_domain must be non-empty")
        if self.max_active_experiments < 1:
            raise ValueError("max_active_experiments must be >= 1")


@dataclass(frozen=True)
class MutexCandidateInput:
    """Candidate routed arm submitted for mutex and orthogonal priority resolution."""

    request_id: str
    exp_key: str
    layer_id: str
    mutex_domain: str
    priority_rank: int
    specificity_score: int
    arm_id: str
    strategy: str
    slot: int
    version: int
    config_hash: str
    is_matched: bool = True
    reason_code: str = "ROUTED_OK"

    def sort_tuple(self) -> tuple[int, int, str, str, str, str]:
        """Return deterministic total-order sort key independent of input list order."""
        return (
            -int(self.priority_rank),
            -int(self.specificity_score),
            self.mutex_domain,
            self.layer_id,
            self.exp_key,
            self.arm_id,
        )


@dataclass(frozen=True)
class SuppressedCandidate:
    """Candidate arm suppressed during mutex or layer arbitration."""

    exp_key: str
    layer_id: str
    mutex_domain: str
    arm_id: str
    suppressed_by_exp: str
    reason_code: str


@dataclass(frozen=True)
class ConflictResolutionEntry:
    """Audit entry describing how competing candidates in a domain were resolved."""

    mutex_domain: str
    winner_exp_key: str
    winner_layer_id: str
    winner_arm_id: str
    competing_exp_keys: tuple[str, ...]
    resolution_rule: str


@dataclass(frozen=True)
class MutexArbitrationResult:
    """Complete deterministic arbitration view for a single sharpening request."""

    request_id: str
    config_hash: str
    effective_arms: tuple[MutexCandidateInput, ...]
    suppressed_arms: tuple[SuppressedCandidate, ...] = field(default_factory=tuple)
    conflict_entries: tuple[ConflictResolutionEntry, ...] = field(default_factory=tuple)
    cache_hit: bool = False
    view_digest: str = ""
