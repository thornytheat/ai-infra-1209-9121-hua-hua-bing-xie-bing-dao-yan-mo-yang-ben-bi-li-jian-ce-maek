"""Mutual-exclusion domain and orthogonal layer arbitration matrix subpackage."""

from .contracts import (
    ConflictResolutionEntry,
    MutexArbitrationResult,
    MutexCandidateInput,
    MutexDomainPolicy,
    SuppressedCandidate,
)
from .service import HollowMutexMatrixService

__all__ = [
    "ConflictResolutionEntry",
    "HollowMutexMatrixService",
    "MutexArbitrationResult",
    "MutexCandidateInput",
    "MutexDomainPolicy",
    "SuppressedCandidate",
]
