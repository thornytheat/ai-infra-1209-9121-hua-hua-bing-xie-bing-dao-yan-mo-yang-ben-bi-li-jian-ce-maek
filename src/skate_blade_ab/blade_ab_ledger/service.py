"""SHA-256 hash-chained ledger service with tamper verification and atomic JSON export."""

from __future__ import annotations

import json
from pathlib import Path
import threading
from typing import Any

from skate_blade_ab.rink_wal_store import (
    RinkWalStore,
    atomic_write_json,
    canonical_sha256,
    utc_now_iso,
)

from .contracts import (
    GENESIS_PREV_HASH,
    LEDGER_ENTRY_CONFIG_ROTATED,
    LedgerEntryRecord,
    LedgerExportSnapshot,
    LedgerVerificationResult,
    VERIFY_BROKEN_LINK,
    VERIFY_EMPTY,
    VERIFY_HASH_MISMATCH,
    VERIFY_OK,
    VERIFY_SEQ_GAP,
)


class BladeAbLedgerService:
    """Persists hash-chained assignment & breaker trip events in SQLite WAL."""

    def __init__(self, store: RinkWalStore | None = None) -> None:
        self.store = store or RinkWalStore(":memory:")
        self._lock = threading.RLock()
        self._active_config_hash = ""
        self._cached_summary: LedgerVerificationResult | None = None
        self._invalidations = 0

    @staticmethod
    def compute_entry_hash(
        seq_no: int,
        entry_type: str,
        config_hash: str,
        prev_hash: str,
        payload: dict[str, Any],
        created_at_utc: str,
    ) -> str:
        """Compute canonical SHA-256 hash sealing one ledger entry to its predecessor."""
        envelope = {
            "seq_no": int(seq_no),
            "entry_type": str(entry_type),
            "config_hash": str(config_hash),
            "prev_hash": str(prev_hash),
            "payload": payload,
            "created_at_utc": str(created_at_utc),
        }
        return canonical_sha256(envelope)

    def invalidate_cache(self, new_config_hash: str = "", reason: str = "") -> int:
        """Clear cached ledger summary and optionally record config rotation epoch."""
        with self._lock:
            had_cache = 1 if self._cached_summary is not None else 0
            self._cached_summary = None
            if new_config_hash:
                self._active_config_hash = new_config_hash
            self._invalidations += 1
        if new_config_hash and reason:
            self.append_entry(
                entry_type=LEDGER_ENTRY_CONFIG_ROTATED,
                config_hash=new_config_hash,
                payload={"reason": reason, "new_config_hash": new_config_hash},
            )
        return had_cache

    def cache_stats(self) -> dict[str, int | str | bool]:
        """Return current config_hash and cache invalidation statistics."""
        with self._lock:
            return {
                "active_config_hash": self._active_config_hash,
                "summary_cached": self._cached_summary is not None,
                "invalidations": self._invalidations,
            }

    def append_entry(
        self,
        entry_type: str,
        config_hash: str,
        payload: dict[str, Any],
        created_at_utc: str | None = None,
    ) -> LedgerEntryRecord:
        """Append a tamper-evident entry to the SHA-256 hash chain."""
        ts = created_at_utc or utc_now_iso()
        effective_hash = config_hash or self._active_config_hash or "unhashed"
        with self.store.begin_immediate() as conn:
            row = conn.execute(
                "SELECT seq_no, entry_hash FROM blade_ledger_entries ORDER BY seq_no DESC LIMIT 1"
            ).fetchone()
            if row is None:
                seq_no = 1
                prev_hash = GENESIS_PREV_HASH
            else:
                seq_no = int(row["seq_no"]) + 1
                prev_hash = str(row["entry_hash"])

            entry_hash = self.compute_entry_hash(
                seq_no=seq_no,
                entry_type=entry_type,
                config_hash=effective_hash,
                prev_hash=prev_hash,
                payload=payload,
                created_at_utc=ts,
            )
            payload_json = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
            conn.execute(
                """
                INSERT INTO blade_ledger_entries (
                    seq_no, entry_type, config_hash, prev_hash, entry_hash, payload_json, created_at_utc
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (seq_no, entry_type, effective_hash, prev_hash, entry_hash, payload_json, ts),
            )
        with self._lock:
            self._cached_summary = None
            if config_hash:
                self._active_config_hash = config_hash
        return LedgerEntryRecord(
            seq_no=seq_no,
            entry_type=entry_type,
            config_hash=effective_hash,
            prev_hash=prev_hash,
            entry_hash=entry_hash,
            payload=dict(payload),
            created_at_utc=ts,
        )

    def list_entries(self, limit: int | None = None, entry_type: str | None = None) -> list[LedgerEntryRecord]:
        """Read ordered ledger records from SQLite WAL."""
        with self.store.read_conn() as conn:
            sql = (
                "SELECT seq_no, entry_type, config_hash, prev_hash, entry_hash, payload_json, created_at_utc "
                "FROM blade_ledger_entries"
            )
            params: list[Any] = []
            if entry_type:
                sql += " WHERE entry_type = ?"
                params.append(entry_type)
            sql += " ORDER BY seq_no ASC"
            if limit is not None and limit > 0:
                sql += " LIMIT ?"
                params.append(int(limit))
            rows = conn.execute(sql, tuple(params)).fetchall()

        records: list[LedgerEntryRecord] = []
        for row in rows:
            records.append(
                LedgerEntryRecord(
                    seq_no=int(row["seq_no"]),
                    entry_type=str(row["entry_type"]),
                    config_hash=str(row["config_hash"]),
                    prev_hash=str(row["prev_hash"]),
                    entry_hash=str(row["entry_hash"]),
                    payload=json.loads(str(row["payload_json"])),
                    created_at_utc=str(row["created_at_utc"]),
                )
            )
        return records

    def verify_chain(self, use_cache: bool = False) -> LedgerVerificationResult:
        """Walk every entry in sequence order and verify hash-chain integrity."""
        if use_cache:
            with self._lock:
                if self._cached_summary is not None:
                    return self._cached_summary

        entries = self.list_entries()
        if not entries:
            res = LedgerVerificationResult(
                valid=True,
                status_code=VERIFY_EMPTY,
                total_entries=0,
                head_seq_no=0,
                head_hash=GENESIS_PREV_HASH,
                counts_by_type={},
            )
            with self._lock:
                self._cached_summary = res
            return res

        expected_seq = 1
        expected_prev = GENESIS_PREV_HASH
        counts: dict[str, int] = {}

        for entry in entries:
            counts[entry.entry_type] = counts.get(entry.entry_type, 0) + 1
            if entry.seq_no != expected_seq:
                res = LedgerVerificationResult(
                    valid=False,
                    status_code=VERIFY_SEQ_GAP,
                    total_entries=len(entries),
                    head_seq_no=entries[-1].seq_no,
                    head_hash=entries[-1].entry_hash,
                    broken_seq_no=entry.seq_no,
                    failure_detail=f"expected seq_no={expected_seq}, got {entry.seq_no}",
                    counts_by_type=counts,
                )
                return res

            if entry.prev_hash != expected_prev:
                res = LedgerVerificationResult(
                    valid=False,
                    status_code=VERIFY_BROKEN_LINK,
                    total_entries=len(entries),
                    head_seq_no=entries[-1].seq_no,
                    head_hash=entries[-1].entry_hash,
                    broken_seq_no=entry.seq_no,
                    failure_detail=f"prev_hash mismatch at seq {entry.seq_no}",
                    counts_by_type=counts,
                )
                return res

            recomputed = self.compute_entry_hash(
                seq_no=entry.seq_no,
                entry_type=entry.entry_type,
                config_hash=entry.config_hash,
                prev_hash=entry.prev_hash,
                payload=entry.payload,
                created_at_utc=entry.created_at_utc,
            )
            if recomputed != entry.entry_hash:
                res = LedgerVerificationResult(
                    valid=False,
                    status_code=VERIFY_HASH_MISMATCH,
                    total_entries=len(entries),
                    head_seq_no=entries[-1].seq_no,
                    head_hash=entries[-1].entry_hash,
                    broken_seq_no=entry.seq_no,
                    failure_detail=f"entry_hash mismatch at seq {entry.seq_no}",
                    counts_by_type=counts,
                )
                return res

            expected_seq += 1
            expected_prev = entry.entry_hash

        res = LedgerVerificationResult(
            valid=True,
            status_code=VERIFY_OK,
            total_entries=len(entries),
            head_seq_no=entries[-1].seq_no,
            head_hash=entries[-1].entry_hash,
            counts_by_type=counts,
        )
        with self._lock:
            self._cached_summary = res
        return res

    def export_snapshot_atomic(self, output_path: str | Path) -> LedgerExportSnapshot:
        """Atomically export full verified ledger snapshot as JSON."""
        verification = self.verify_chain(use_cache=False)
        entries = self.list_entries()
        exported_at = utc_now_iso()
        with self._lock:
            active_hash = self._active_config_hash

        payload = {
            "exported_at_utc": exported_at,
            "active_config_hash": active_hash,
            "verification": {
                "valid": verification.valid,
                "status_code": verification.status_code,
                "total_entries": verification.total_entries,
                "head_seq_no": verification.head_seq_no,
                "head_hash": verification.head_hash,
                "broken_seq_no": verification.broken_seq_no,
                "failure_detail": verification.failure_detail,
                "counts_by_type": verification.counts_by_type,
            },
            "entries": [item.to_dict() for item in entries],
        }
        dest = atomic_write_json(output_path, payload)
        return LedgerExportSnapshot(
            export_path=str(dest),
            exported_at_utc=exported_at,
            active_config_hash=active_hash,
            verification=verification,
            entries_exported=len(entries),
        )
