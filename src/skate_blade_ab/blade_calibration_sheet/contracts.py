"""Data contracts for pre-game blade calibration sheets and measurement lineage.

A calibration sheet describes *how* raw blade-groove readings were captured: the
physical unit (millimetres or inches) and the instrument zero-point offset. The
breaker gate normalizes every reading through the sheet before any guardrail
judgement, so that the same physical batch always yields the same stop-grinding
verdict regardless of gauge conventions.
"""

from __future__ import annotations

from dataclasses import dataclass, field


UNIT_MM = "mm"
UNIT_INCH = "inch"

# 1 international inch == 25.4 mm exactly.
INCH_TO_MM_FACTOR = 25.4

CALIBRATION_STATUS_DRAFT = "DRAFT"
CALIBRATION_STATUS_SEALED = "SEALED"
CALIBRATION_STATUS_SUPERSEDED = "SUPERSEDED"

MEASUREMENT_STATUS_ACTIVE = "ACTIVE"
MEASUREMENT_STATUS_WITHDRAWN = "WITHDRAWN"


class StaleCalibrationConflictError(Exception):
    """Raised when a calibration sheet bound to an old config_hash signs a rollback."""

    def __init__(self, sheet_id: str, sheet_config_hash: str, active_config_hash: str) -> None:
        self.sheet_id = sheet_id
        self.sheet_config_hash = sheet_config_hash
        self.active_config_hash = active_config_hash
        super().__init__(
            f"STALE_CALIBRATION_CONFLICT: sheet={sheet_id} bound to {sheet_config_hash!r}, "
            f"active config_hash={active_config_hash!r}; rollback signing refused"
        )


@dataclass(frozen=True)
class NormalizedReading:
    """A single reading converted to millimetres with the instrument offset removed."""

    measurement_id: str
    raw_value: float
    normalized_mm: float
    source_unit: str
    gauge_zero_offset: float


@dataclass(frozen=True)
class BladeMeasurementRecord:
    """One blade-groove measurement with full withdrawal lineage."""

    measurement_id: str
    unit_key: str
    arm_id: str
    readings: tuple[float, ...]
    unit: str = UNIT_MM
    gauge_zero_offset: float = 0.0
    status: str = MEASUREMENT_STATUS_ACTIVE
    withdrawn_reason: str = ""

    @classmethod
    def from_dict(cls, raw: dict[str, object]) -> BladeMeasurementRecord:
        """Build a measurement record from a JSON-style mapping."""
        return cls(
            measurement_id=str(raw["measurement_id"]),
            unit_key=str(raw["unit_key"]),
            arm_id=str(raw["arm_id"]),
            readings=tuple(float(x) for x in raw.get("readings", ())),
            unit=str(raw.get("unit", UNIT_MM)),
            gauge_zero_offset=float(raw.get("gauge_zero_offset", 0.0)),
            status=str(raw.get("status", MEASUREMENT_STATUS_ACTIVE)),
            withdrawn_reason=str(raw.get("withdrawn_reason", "")),
        )


@dataclass(frozen=True)
class CalibrationSheet:
    """Sealed pre-game calibration sheet bound to one experiment config revision."""

    sheet_id: str
    exp_key: str
    config_hash: str
    source_unit: str = UNIT_MM
    gauge_zero_offset: float = 0.0
    status: str = CALIBRATION_STATUS_SEALED
    sealed_at_utc: str = ""
    measurements: tuple[BladeMeasurementRecord, ...] = field(default_factory=tuple)

    @classmethod
    def from_dict(cls, raw: dict[str, object]) -> CalibrationSheet:
        """Build a calibration sheet from a JSON-style mapping."""
        measurements = tuple(
            BladeMeasurementRecord.from_dict(item)
            for item in raw.get("measurements", ())  # type: ignore[arg-type]
        )
        return cls(
            sheet_id=str(raw["sheet_id"]),
            exp_key=str(raw["exp_key"]),
            config_hash=str(raw["config_hash"]),
            source_unit=str(raw.get("source_unit", UNIT_MM)),
            gauge_zero_offset=float(raw.get("gauge_zero_offset", 0.0)),
            status=str(raw.get("status", CALIBRATION_STATUS_SEALED)),
            sealed_at_utc=str(raw.get("sealed_at_utc", "")),
            measurements=measurements,
        )
