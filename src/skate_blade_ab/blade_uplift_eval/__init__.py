"""Numerically stable Softmax/LogSumExp scoring and CUPED uplift estimation subpackage."""

from .contracts import (
    CupedObservation,
    CupedUpliftReport,
    DecimalParityCheck,
    SoftmaxScoreResult,
)
from .service import BladeUpliftEvalService

__all__ = [
    "BladeUpliftEvalService",
    "CupedObservation",
    "CupedUpliftReport",
    "DecimalParityCheck",
    "SoftmaxScoreResult",
]
