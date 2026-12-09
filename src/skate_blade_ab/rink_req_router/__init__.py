"""Deterministic salted hash-bucketing and UTC half-open window routing subpackage."""

from .contracts import (
    ArmAllocationSpec,
    ExperimentWindowSpec,
    RoutedCandidateArm,
    RouterBatchReport,
    RoutingRequestEnvelope,
    WindowOverlapConflict,
)
from .service import RinkReqRouterService

__all__ = [
    "ArmAllocationSpec",
    "ExperimentWindowSpec",
    "RinkReqRouterService",
    "RoutedCandidateArm",
    "RouterBatchReport",
    "RoutingRequestEnvelope",
    "WindowOverlapConflict",
]
