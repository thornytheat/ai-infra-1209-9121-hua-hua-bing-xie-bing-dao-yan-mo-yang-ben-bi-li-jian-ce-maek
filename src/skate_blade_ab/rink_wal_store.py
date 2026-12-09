"""SQLite WAL persistence store and atomic JSON snapshot primitives for skate_blade_ab."""

from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import threading
from typing import Any, Iterator


def utc_now_iso() -> str:
    """Return current UTC timestamp in canonical ISO-8601 Z format."""
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_utc_timestamp(raw_ts: str) -> datetime:
    """Parse ISO-8601 timestamp requiring explicit timezone info and normalize to UTC."""
    if not isinstance(raw_ts, str) or not raw_ts.strip():
        raise ValueError("INVALID_TIMESTAMP_TZ: empty timestamp")
    normalized = raw_ts.strip()
    if normalized.endswith("Z"):
        normalized = normalized[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(normalized)
    except ValueError as exc:
        raise ValueError(f"INVALID_TIMESTAMP_TZ: {raw_ts!r}") from exc
    if dt.tzinfo is None or dt.utcoffset() is None:
        raise ValueError(f"INVALID_TIMESTAMP_TZ: naive timestamp without tzinfo {raw_ts!r}")
    return dt.astimezone(timezone.utc)


def canonical_sha256(payload: Any) -> str:
    """Compute deterministic SHA-256 hex digest over canonical JSON encoding."""
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def atomic_write_json(target_path: str | Path, payload: Any) -> Path:
    """Atomically write JSON payload to target_path via temp file + fsync + os.replace."""
    dest = Path(target_path)
    dest.parent.mkdir(parents=True, exist_ok=True)
    serialized = json.dumps(payload, indent=2, ensure_ascii=False, sort_keys=True) + "\n"
    fd, tmp_name = tempfile.mkstemp(prefix=f".{dest.name}.", suffix=".tmp", dir=str(dest.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(serialized)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, dest)
    except Exception:
        if tmp_path.exists():
            tmp_path.unlink(missing_ok=True)
        raise
    return dest


class RinkWalStore:
    """Thread-safe SQLite WAL persistence wrapper with graceful fallback to in-memory store."""

    _SCHEMA_SQL = """
    CREATE TABLE IF NOT EXISTS blade_exp_versions (
        exp_key TEXT PRIMARY KEY,
        layer_id TEXT NOT NULL,
        mutex_domain TEXT NOT NULL,
        priority_rank INTEGER NOT NULL,
        specificity_score INTEGER NOT NULL,
        status TEXT NOT NULL,
        version INTEGER NOT NULL,
        config_hash TEXT NOT NULL,
        control_arm TEXT NOT NULL,
        exp_start_utc TEXT NOT NULL,
        exp_end_utc TEXT NOT NULL,
        arms_json TEXT NOT NULL,
        updated_at_utc TEXT NOT NULL
    );

    CREATE TABLE IF NOT EXISTS blade_invalidation_events (
        event_id INTEGER PRIMARY KEY AUTOINCREMENT,
        exp_key TEXT NOT NULL,
        old_config_hash TEXT NOT NULL,
        new_config_hash TEXT NOT NULL,
        trigger_reason TEXT NOT NULL,
        new_version INTEGER NOT NULL,
        emitted_at_utc TEXT NOT NULL
    );

    CREATE TABLE IF NOT EXISTS blade_ledger_entries (
        seq_no INTEGER PRIMARY KEY,
        entry_type TEXT NOT NULL,
        config_hash TEXT NOT NULL,
        prev_hash TEXT NOT NULL,
        entry_hash TEXT NOT NULL,
        payload_json TEXT NOT NULL,
        created_at_utc TEXT NOT NULL
    );
    """

    def __init__(self, db_path: str | Path = ":memory:", fallback_on_error: bool = True) -> None:
        self.requested_path = str(db_path)
        self.fallback_on_error = fallback_on_error
        self.storage_mode = "wal_file"
        self.degraded = False
        self.fallback_reason = ""
        self._lock = threading.RLock()
        self._conn = self._open_connection(self.requested_path)
        self._init_schema()

    def _open_connection(self, raw_path: str) -> sqlite3.Connection:
        if raw_path == ":memory:":
            self.storage_mode = "memory"
            conn = sqlite3.connect(":memory:", check_same_thread=False, isolation_level=None)
            conn.row_factory = sqlite3.Row
            return conn
        target = Path(raw_path)
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            conn = sqlite3.connect(str(target), check_same_thread=False, isolation_level=None)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA journal_mode=WAL;")
            conn.execute("PRAGMA synchronous=NORMAL;")
            conn.execute("PRAGMA busy_timeout=5000;")
            self.storage_mode = "wal_file"
            return conn
        except (OSError, sqlite3.Error) as exc:
            if not self.fallback_on_error:
                raise
            self.degraded = True
            self.storage_mode = "memory_fallback"
            self.fallback_reason = f"{type(exc).__name__}: {exc}"
            conn = sqlite3.connect(":memory:", check_same_thread=False, isolation_level=None)
            conn.row_factory = sqlite3.Row
            return conn

    def _init_schema(self) -> None:
        with self._lock:
            self._conn.executescript(self._SCHEMA_SQL)

    @contextmanager
    def begin_immediate(self) -> Iterator[sqlite3.Connection]:
        """Acquire a serialized BEGIN IMMEDIATE transaction lock."""
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE;")
            try:
                yield self._conn
                self._conn.execute("COMMIT;")
            except Exception:
                self._conn.execute("ROLLBACK;")
                raise

    @contextmanager
    def read_conn(self) -> Iterator[sqlite3.Connection]:
        """Acquire thread-safe read access to the SQLite connection."""
        with self._lock:
            yield self._conn

    def status_snapshot(self) -> dict[str, Any]:
        """Return storage diagnostics for health checks and operational reports."""
        with self._lock:
            exp_count = self._conn.execute("SELECT COUNT(*) FROM blade_exp_versions").fetchone()[0]
            inv_count = self._conn.execute("SELECT COUNT(*) FROM blade_invalidation_events").fetchone()[0]
            led_count = self._conn.execute("SELECT COUNT(*) FROM blade_ledger_entries").fetchone()[0]
        return {
            "requested_path": self.requested_path,
            "storage_mode": self.storage_mode,
            "degraded": self.degraded,
            "fallback_reason": self.fallback_reason,
            "experiment_rows": int(exp_count),
            "invalidation_rows": int(inv_count),
            "ledger_rows": int(led_count),
        }

    def close(self) -> None:
        """Close the underlying SQLite connection safely."""
        with self._lock:
            self._conn.close()
