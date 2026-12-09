"""Data contracts for SHA-256 hash-chained experiment ledger and tamper verification."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


GENESIS_PREV_HASH = "0" * 64

LEDGER_ENTRY_ASSIGNMENT = "ASSIGNMENT_DECISION"
LEDGER_ENTRY_BREAKER_TRIP = "BREAKER_TRIP_ROLLBACK"
LEDGER_ENTRY_MANUAL_ROLLBACK = "MANUAL_ROLLBACK"
LEDGER_ENTRY_EXP_PUBLISH = "EXPERIMENT_PUBLISHED"
LEDGER_ENTRY_CONFIG_ROTATED = "CONFIG_HASH_ROTATED"

VERIFY_OK = "LEDGER_CHAIN_VALID"
VERIFY_EMPTY = "LEDGER_EMPTY"
VERIFY_HASH_MISMATCH = "TAMPER_HASH_MISMATCH"
VERIFY_BROKEN_LINK = "CHAIN_LINK_BROKEN"
VERIFY_SEQ_GAP = "SEQ_GAP_DETECTED"


@dataclass(frozen=True)
class LedgerEntryRecord:
    """Single immutable SHA-256 hash-chained ledger record."""

    seq_no: int
    entry_type: str
    config_hash: str
    prev_hash: str
    entry_hash: str
    payload: dict[str, Any]
    created_at_utc: str

    def to_dict(self) -> dict[str, Any]:
        """Serialize ledger entry into JSON-compatible dictionary."""
        return {
            "seq_no": self.seq_no,
            "entry_type": self.entry_type,
            "config_hash": self.config_hash,
            "prev_hash": self.prev_hash,
            "entry_hash": self.entry_hash,
            "payload": self.payload,
            "created_at_utc": self.created_at_utc,
        }


@dataclass(frozen=True)
class LedgerVerificationResult:
    """Integrity audit report produced by walking the full ledger hash chain."""

    valid: bool
    status_code: str
    total_entries: int
    head_seq_no: int
    head_hash: str
    broken_seq_no: int | None = None
    failure_detail: str = ""
    counts_by_type: dict[str, int] = field(default_factory=dict)


@dataclass(frozen=True)
class LedgerExportSnapshot:
    """Atomic JSON export summary containing chain verification and entries."""

    export_path: str
    exported_at_utc: str
    active_config_hash: str
    verification: LedgerVerificationResult
    entries_exported: int
