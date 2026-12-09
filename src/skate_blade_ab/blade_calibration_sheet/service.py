"""Pre-game calibration sheet service: normalization, lineage, withdrawal, stale guard.

Normalization rule (applied uniformly to every raw reading):

    1. Convert the reading to millimetres (inch readings multiply by 25.4).
    2. Subtract the instrument gauge zero-point offset, expressed in the *same*
       unit as the reading, after converting that offset to millimetres too.

Because both unit conversion and zero-point subtraction are deterministic and
happen before any guardrail math, the same physical batch yields identical
stop-grinding verdicts whether the gauge reported mm, inches, or carried a
large optical-instrument offset.
"""

from __future__ import annotations

import threading
from typing import Iterable

from skate_blade_ab.rink_wal_store import canonical_sha256, utc_now_iso

from .contracts import (
    CALIBRATION_STATUS_SEALED,
    CALIBRATION_STATUS_SUPERSEDED,
    INCH_TO_MM_FACTOR,
    MEASUREMENT_STATUS_ACTIVE,
    MEASUREMENT_STATUS_WITHDRAWN,
    UNIT_INCH,
    UNIT_MM,
    BladeMeasurementRecord,
    CalibrationSheet,
    NormalizedReading,
    StaleCalibrationConflictError,
)


class BladeCalibrationSheetService:
    """Owns calibration-sheet normalization, lineage, and withdrawal re-adjudication."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._sheets: dict[str, CalibrationSheet] = {}
        self._measurement_index: dict[str, tuple[str, str]] = {}
        # measurement_id -> list of signed decision references (decision_key)
        self._decision_lineage: dict[str, list[str]] = {}

    @staticmethod
    def normalize_reading(raw_value: float, unit: str, gauge_zero_offset: float) -> float:
        """Convert one raw reading to offset-free millimetres deterministically."""
        if unit == UNIT_MM:
            factor = 1.0
        elif unit == UNIT_INCH:
            factor = INCH_TO_MM_FACTOR
        else:
            raise ValueError(f"unsupported calibration unit={unit!r}; expected {UNIT_MM!r} or {UNIT_INCH!r}")
        value_mm = float(raw_value) * factor
        offset_mm = float(gauge_zero_offset) * factor
        return value_mm - offset_mm

    @staticmethod
    def sheet_fingerprint(sheet: CalibrationSheet) -> str:
        """Compute a deterministic fingerprint over the sheet's normalization inputs."""
        payload = {
            "sheet_id": sheet.sheet_id,
            "exp_key": sheet.exp_key,
            "config_hash": sheet.config_hash,
            "source_unit": sheet.source_unit,
            "gauge_zero_offset": sheet.gauge_zero_offset,
            "measurements": [
                {
                    "measurement_id": m.measurement_id,
                    "unit_key": m.unit_key,
                    "arm_id": m.arm_id,
                    "readings": list(m.readings),
                    "unit": m.unit,
                    "gauge_zero_offset": m.gauge_zero_offset,
                    "status": m.status,
                }
                for m in sheet.measurements
            ],
        }
        return canonical_sha256(payload)

    def seal_sheet(
        self,
        sheet_id: str,
        exp_key: str,
        config_hash: str,
        measurements: Iterable[dict[str, object] | BladeMeasurementRecord],
        source_unit: str = UNIT_MM,
        gauge_zero_offset: float = 0.0,
        sealed_at_utc: str | None = None,
    ) -> CalibrationSheet:
        """Register a sealed calibration sheet bound to an experiment config_hash."""
        records: list[BladeMeasurementRecord] = []
        for item in measurements:
            record = item if isinstance(item, BladeMeasurementRecord) else BladeMeasurementRecord.from_dict(item)
            records.append(record)
        sheet = CalibrationSheet(
            sheet_id=sheet_id,
            exp_key=exp_key,
            config_hash=config_hash,
            source_unit=source_unit,
            gauge_zero_offset=float(gauge_zero_offset),
            status=CALIBRATION_STATUS_SEALED,
            sealed_at_utc=sealed_at_utc or utc_now_iso(),
            measurements=tuple(records),
        )
        with self._lock:
            previous = self._sheets.get(sheet_id)
            if previous is not None and previous.config_hash != config_hash:
                # Keep lineage of the retired sheet but never let it sign again.
                self._sheets[sheet_id] = _supersede(previous)
            self._sheets[sheet_id] = sheet
            for rec in sheet.measurements:
                self._measurement_index[rec.measurement_id] = (sheet_id, rec.unit_key)
        return sheet

    def get_sheet(self, sheet_id: str) -> CalibrationSheet | None:
        """Return the registered calibration sheet."""
        with self._lock:
            return self._sheets.get(sheet_id)

    def require_current_sheet(self, sheet_id: str, active_config_hash: str) -> CalibrationSheet:
        """Return the sheet only if it is still bound to the active config_hash.

        Concurrent experiment republishing rotates the global config_hash. A sheet
        sealed against the previous revision must not sign a rollback certificate,
        so a mismatch raises StaleCalibrationConflictError.
        """
        with self._lock:
            sheet = self._sheets.get(sheet_id)
        if sheet is None:
            raise KeyError(f"calibration sheet {sheet_id!r} not found")
        if sheet.status == CALIBRATION_STATUS_SUPERSEDED or sheet.config_hash != active_config_hash:
            raise StaleCalibrationConflictError(sheet_id, sheet.config_hash, active_config_hash)
        return sheet

    def normalize_measurement(self, record: BladeMeasurementRecord) -> list[NormalizedReading]:
        """Normalize every reading of one measurement through its gauge convention."""
        unit = record.unit
        offset = record.gauge_zero_offset
        return [
            NormalizedReading(
                measurement_id=record.measurement_id,
                raw_value=raw,
                normalized_mm=self.normalize_reading(raw, unit, offset),
                source_unit=unit,
                gauge_zero_offset=offset,
            )
            for raw in record.readings
        ]

    def normalized_series_mm(self, sheet: CalibrationSheet) -> dict[str, list[float]]:
        """Return offset-free millimetre series keyed by measurement_id."""
        out: dict[str, list[float]] = {}
        for rec in sheet.measurements:
            if rec.status == MEASUREMENT_STATUS_WITHDRAWN:
                continue
            out[rec.measurement_id] = [
                self.normalize_reading(raw, rec.unit, rec.gauge_zero_offset) for raw in rec.readings
            ]
        return out

    def record_signed_decision(self, measurement_id: str, decision_key: str) -> None:
        """Link an issued stop-grinding decision to the measurement it relied on."""
        with self._lock:
            self._decision_lineage.setdefault(measurement_id, []).append(decision_key)

    def decisions_relying_on(self, measurement_id: str) -> tuple[str, ...]:
        """Return all signed decision keys that consumed a given measurement."""
        with self._lock:
            return tuple(self._decision_lineage.get(measurement_id, ()))

    def withdraw_measurement(
        self,
        sheet_id: str,
        measurement_id: str,
        reason: str,
    ) -> BladeMeasurementRecord:
        """Mark one measurement as withdrawn and return the updated record."""
        with self._lock:
            sheet = self._sheets.get(sheet_id)
            if sheet is None:
                raise KeyError(f"calibration sheet {sheet_id!r} not found")
            updated: list[BladeMeasurementRecord] = []
            target: BladeMeasurementRecord | None = None
            for rec in sheet.measurements:
                if rec.measurement_id == measurement_id:
                    if rec.status == MEASUREMENT_STATUS_WITHDRAWN:
                        return rec
                    target = BladeMeasurementRecord(
                        measurement_id=rec.measurement_id,
                        unit_key=rec.unit_key,
                        arm_id=rec.arm_id,
                        readings=rec.readings,
                        unit=rec.unit,
                        gauge_zero_offset=rec.gauge_zero_offset,
                        status=MEASUREMENT_STATUS_WITHDRAWN,
                        withdrawn_reason=reason,
                    )
                    updated.append(target)
                else:
                    updated.append(rec)
            if target is None:
                raise KeyError(f"measurement {measurement_id!r} not found in sheet {sheet_id!r}")
            self._sheets[sheet_id] = CalibrationSheet(
                sheet_id=sheet.sheet_id,
                exp_key=sheet.exp_key,
                config_hash=sheet.config_hash,
                source_unit=sheet.source_unit,
                gauge_zero_offset=sheet.gauge_zero_offset,
                status=sheet.status,
                sealed_at_utc=sheet.sealed_at_utc,
                measurements=tuple(updated),
            )
            return target

    def withdrawn_unit_keys(self, sheet_id: str) -> tuple[str, ...]:
        """Return unit_keys whose measurements have been withdrawn."""
        with self._lock:
            sheet = self._sheets.get(sheet_id)
            if sheet is None:
                return ()
            return tuple(
                rec.unit_key for rec in sheet.measurements if rec.status == MEASUREMENT_STATUS_WITHDRAWN
            )

    def active_measurements(self, sheet_id: str) -> tuple[BladeMeasurementRecord, ...]:
        """Return only non-withdrawn measurements of a sheet."""
        with self._lock:
            sheet = self._sheets.get(sheet_id)
            if sheet is None:
                return ()
            return tuple(rec for rec in sheet.measurements if rec.status == MEASUREMENT_STATUS_ACTIVE)


def _supersede(sheet: CalibrationSheet) -> CalibrationSheet:
    return CalibrationSheet(
        sheet_id=sheet.sheet_id,
        exp_key=sheet.exp_key,
        config_hash=sheet.config_hash,
        source_unit=sheet.source_unit,
        gauge_zero_offset=sheet.gauge_zero_offset,
        status=CALIBRATION_STATUS_SUPERSEDED,
        sealed_at_utc=sheet.sealed_at_utc,
        measurements=sheet.measurements,
    )
