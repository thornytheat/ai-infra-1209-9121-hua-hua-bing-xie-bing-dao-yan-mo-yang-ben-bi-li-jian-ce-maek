"""SQLite WAL BEGIN IMMEDIATE optimistic-lock experiment registry & invalidation broadcaster."""

from __future__ import annotations

import json
import threading
from typing import Any, Iterable

from skate_blade_ab.blade_ab_ledger.service import BladeAbLedgerService
from skate_blade_ab.edgebite_breaker_gate.service import EdgeBiteBreakerGateService
from skate_blade_ab.hollow_mutex_matrix.service import HollowMutexMatrixService
from skate_blade_ab.rink_wal_store import RinkWalStore, canonical_sha256, utc_now_iso

from .contracts import (
    CacheInvalidationTarget,
    ConfigInvalidationEvent,
    ExperimentRecord,
    REASON_BREAKER_TRIP,
    REASON_MANUAL_ROLLBACK,
    REASON_PUBLISHED,
    RegistryMutationResult,
    STATUS_ACTIVE,
    STATUS_ROLLED_BACK,
    StaleVersionConflictError,
)


class SkateExpRegistryService:
    """Manages experiment lifecycle with WAL optimistic locks and cache invalidation."""

    def __init__(
        self,
        store: RinkWalStore | None = None,
        mutex_service: HollowMutexMatrixService | None = None,
        breaker_service: EdgeBiteBreakerGateService | None = None,
        ledger_service: BladeAbLedgerService | None = None,
    ) -> None:
        self.store = store or RinkWalStore(":memory:")
        self._lock = threading.RLock()
        self._targets: dict[str, CacheInvalidationTarget] = {}
        if mutex_service is not None:
            self._targets["hollow_mutex_matrix"] = mutex_service
        if breaker_service is not None:
            self._targets["edgebite_breaker_gate"] = breaker_service
        if ledger_service is not None:
            self._targets["blade_ab_ledger"] = ledger_service

    def register_invalidation_target(self, name: str, target: CacheInvalidationTarget) -> None:
        """Attach a downstream service that must clear caches on config_hash change."""
        with self._lock:
            self._targets[name] = target

    @staticmethod
    def compute_experiment_hash(
        exp_key: str,
        layer_id: str,
        mutex_domain: str,
        priority_rank: int,
        specificity_score: int,
        status: str,
        version: int,
        control_arm: str,
        exp_start_utc: str,
        exp_end_utc: str,
        arms: Iterable[dict[str, Any]],
    ) -> str:
        """Compute deterministic SHA-256 fingerprint for one experiment revision."""
        return canonical_sha256(
            {
                "exp_key": exp_key,
                "layer_id": layer_id,
                "mutex_domain": mutex_domain,
                "priority_rank": int(priority_rank),
                "specificity_score": int(specificity_score),
                "status": status,
                "version": int(version),
                "control_arm": control_arm,
                "exp_start_utc": exp_start_utc,
                "exp_end_utc": exp_end_utc,
                "arms": list(arms),
            }
        )

    def _row_to_record(self, row: Any) -> ExperimentRecord:
        return ExperimentRecord(
            exp_key=str(row["exp_key"]),
            layer_id=str(row["layer_id"]),
            mutex_domain=str(row["mutex_domain"]),
            priority_rank=int(row["priority_rank"]),
            specificity_score=int(row["specificity_score"]),
            status=str(row["status"]),
            version=int(row["version"]),
            config_hash=str(row["config_hash"]),
            control_arm=str(row["control_arm"]),
            exp_start_utc=str(row["exp_start_utc"]),
            exp_end_utc=str(row["exp_end_utc"]),
            arms=tuple(json.loads(str(row["arms_json"]))),
            updated_at_utc=str(row["updated_at_utc"]),
        )

    def get_experiment(self, exp_key: str) -> ExperimentRecord | None:
        """Fetch current stored experiment version."""
        with self.store.read_conn() as conn:
            row = conn.execute(
                "SELECT * FROM blade_exp_versions WHERE exp_key = ?",
                (exp_key,),
            ).fetchone()
        return self._row_to_record(row) if row is not None else None

    def list_experiments(self) -> list[ExperimentRecord]:
        """List all experiments sorted deterministically by layer and key."""
        with self.store.read_conn() as conn:
            rows = conn.execute(
                "SELECT * FROM blade_exp_versions ORDER BY layer_id ASC, exp_key ASC"
            ).fetchall()
        return [self._row_to_record(r) for r in rows]

    def current_global_config_hash(self) -> str:
        """Compute global config_hash over all persisted experiment config_hashes."""
        exps = self.list_experiments()
        if not exps:
            return canonical_sha256({"experiments": []})
        return canonical_sha256(
            [
                {
                    "exp_key": e.exp_key,
                    "version": e.version,
                    "status": e.status,
                    "config_hash": e.config_hash,
                }
                for e in exps
            ]
        )

    def seed_if_absent(self, spec: dict[str, Any]) -> bool:
        """Insert initial seed experiment inside BEGIN IMMEDIATE if not already present."""
        exp_key = str(spec["exp_key"])
        arms = list(spec.get("arms", []))
        version = int(spec.get("version", 1))
        status = str(spec.get("status", STATUS_ACTIVE))
        now = utc_now_iso()
        cfg_hash = self.compute_experiment_hash(
            exp_key=exp_key,
            layer_id=str(spec["layer_id"]),
            mutex_domain=str(spec["mutex_domain"]),
            priority_rank=int(spec.get("priority_rank", 50)),
            specificity_score=int(spec.get("specificity_score", 0)),
            status=status,
            version=version,
            control_arm=str(spec["control_arm"]),
            exp_start_utc=str(spec["exp_start_utc"]),
            exp_end_utc=str(spec["exp_end_utc"]),
            arms=arms,
        )
        with self.store.begin_immediate() as conn:
            existing = conn.execute(
                "SELECT 1 FROM blade_exp_versions WHERE exp_key = ?",
                (exp_key,),
            ).fetchone()
            if existing is not None:
                return False
            conn.execute(
                """
                INSERT INTO blade_exp_versions (
                    exp_key, layer_id, mutex_domain, priority_rank, specificity_score,
                    status, version, config_hash, control_arm, exp_start_utc, exp_end_utc,
                    arms_json, updated_at_utc
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    exp_key,
                    str(spec["layer_id"]),
                    str(spec["mutex_domain"]),
                    int(spec.get("priority_rank", 50)),
                    int(spec.get("specificity_score", 0)),
                    status,
                    version,
                    cfg_hash,
                    str(spec["control_arm"]),
                    str(spec["exp_start_utc"]),
                    str(spec["exp_end_utc"]),
                    json.dumps(arms, sort_keys=True, separators=(",", ":")),
                    now,
                ),
            )
            return True

    def _broadcast_invalidation(
        self,
        exp_key: str,
        old_hash: str,
        new_hash: str,
        reason: str,
        new_version: int,
        emitted_at: str,
    ) -> tuple[ConfigInvalidationEvent, dict[str, int]]:
        with self._lock:
            targets_snapshot = list(self._targets.items())

        cleared: dict[str, int] = {}
        notified: list[str] = []
        for name, target in targets_snapshot:
            cleared[name] = int(target.invalidate_cache(new_config_hash=new_hash, reason=reason))
            notified.append(name)

        event = ConfigInvalidationEvent(
            exp_key=exp_key,
            old_config_hash=old_hash,
            new_config_hash=new_hash,
            trigger_reason=reason,
            new_version=new_version,
            emitted_at_utc=emitted_at,
            notified_targets=tuple(notified),
        )
        return event, cleared

    def publish_experiment(
        self,
        spec: dict[str, Any],
        expected_version: int,
        reason: str = REASON_PUBLISHED,
    ) -> RegistryMutationResult:
        """Create (expected_version=0) or update experiment with BEGIN IMMEDIATE optimistic lock."""
        exp_key = str(spec["exp_key"])
        arms = list(spec.get("arms", []))
        now = utc_now_iso()

        with self.store.begin_immediate() as conn:
            row = conn.execute(
                "SELECT * FROM blade_exp_versions WHERE exp_key = ?",
                (exp_key,),
            ).fetchone()

            if row is None:
                if expected_version != 0:
                    raise StaleVersionConflictError(exp_key, expected_version, 0)
                old_hash = ""
                new_version = 1
                status = str(spec.get("status", STATUS_ACTIVE))
                new_hash = self.compute_experiment_hash(
                    exp_key=exp_key,
                    layer_id=str(spec["layer_id"]),
                    mutex_domain=str(spec["mutex_domain"]),
                    priority_rank=int(spec.get("priority_rank", 50)),
                    specificity_score=int(spec.get("specificity_score", 0)),
                    status=status,
                    version=new_version,
                    control_arm=str(spec["control_arm"]),
                    exp_start_utc=str(spec["exp_start_utc"]),
                    exp_end_utc=str(spec["exp_end_utc"]),
                    arms=arms,
                )
                conn.execute(
                    """
                    INSERT INTO blade_exp_versions (
                        exp_key, layer_id, mutex_domain, priority_rank, specificity_score,
                        status, version, config_hash, control_arm, exp_start_utc, exp_end_utc,
                        arms_json, updated_at_utc
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        exp_key,
                        str(spec["layer_id"]),
                        str(spec["mutex_domain"]),
                        int(spec.get("priority_rank", 50)),
                        int(spec.get("specificity_score", 0)),
                        status,
                        new_version,
                        new_hash,
                        str(spec["control_arm"]),
                        str(spec["exp_start_utc"]),
                        str(spec["exp_end_utc"]),
                        json.dumps(arms, sort_keys=True, separators=(",", ":")),
                        now,
                    ),
                )
            else:
                actual_version = int(row["version"])
                if actual_version != expected_version:
                    raise StaleVersionConflictError(exp_key, expected_version, actual_version)
                old_hash = str(row["config_hash"])
                new_version = actual_version + 1
                layer_id = str(spec.get("layer_id", row["layer_id"]))
                mutex_domain = str(spec.get("mutex_domain", row["mutex_domain"]))
                priority_rank = int(spec.get("priority_rank", row["priority_rank"]))
                specificity_score = int(spec.get("specificity_score", row["specificity_score"]))
                status = str(spec.get("status", row["status"]))
                control_arm = str(spec.get("control_arm", row["control_arm"]))
                exp_start_utc = str(spec.get("exp_start_utc", row["exp_start_utc"]))
                exp_end_utc = str(spec.get("exp_end_utc", row["exp_end_utc"]))
                arms_to_save = arms if "arms" in spec else json.loads(str(row["arms_json"]))

                new_hash = self.compute_experiment_hash(
                    exp_key=exp_key,
                    layer_id=layer_id,
                    mutex_domain=mutex_domain,
                    priority_rank=priority_rank,
                    specificity_score=specificity_score,
                    status=status,
                    version=new_version,
                    control_arm=control_arm,
                    exp_start_utc=exp_start_utc,
                    exp_end_utc=exp_end_utc,
                    arms=arms_to_save,
                )
                cursor = conn.execute(
                    """
                    UPDATE blade_exp_versions
                    SET layer_id = ?, mutex_domain = ?, priority_rank = ?, specificity_score = ?,
                        status = ?, version = ?, config_hash = ?, control_arm = ?,
                        exp_start_utc = ?, exp_end_utc = ?, arms_json = ?, updated_at_utc = ?
                    WHERE exp_key = ? AND version = ?
                    """,
                    (
                        layer_id,
                        mutex_domain,
                        priority_rank,
                        specificity_score,
                        status,
                        new_version,
                        new_hash,
                        control_arm,
                        exp_start_utc,
                        exp_end_utc,
                        json.dumps(arms_to_save, sort_keys=True, separators=(",", ":")),
                        now,
                        exp_key,
                        expected_version,
                    ),
                )
                if cursor.rowcount != 1:
                    raise StaleVersionConflictError(exp_key, expected_version, actual_version)

            updated_row = conn.execute(
                "SELECT * FROM blade_exp_versions WHERE exp_key = ?",
                (exp_key,),
            ).fetchone()
            exp_rec = self._row_to_record(updated_row)

            all_rows = conn.execute(
                "SELECT exp_key, version, status, config_hash FROM blade_exp_versions ORDER BY layer_id ASC, exp_key ASC"
            ).fetchall()
            global_hash = canonical_sha256(
                [
                    {
                        "exp_key": str(r["exp_key"]),
                        "version": int(r["version"]),
                        "status": str(r["status"]),
                        "config_hash": str(r["config_hash"]),
                    }
                    for r in all_rows
                ]
            )
            conn.execute(
                """
                INSERT INTO blade_invalidation_events (
                    exp_key, old_config_hash, new_config_hash, trigger_reason, new_version, emitted_at_utc
                ) VALUES (?, ?, ?, ?, ?, ?)
                """,
                (exp_key, old_hash, global_hash, reason, new_version, now),
            )

        inv_event, cleared = self._broadcast_invalidation(
            exp_key=exp_key,
            old_hash=old_hash,
            new_hash=global_hash,
            reason=reason,
            new_version=new_version,
            emitted_at=now,
        )
        return RegistryMutationResult(
            experiment=exp_rec,
            global_config_hash=global_hash,
            invalidation_event=inv_event,
            cleared_cache_entries=cleared,
        )

    def trip_and_rollback(
        self,
        exp_key: str,
        expected_version: int,
        reason: str = REASON_BREAKER_TRIP,
    ) -> RegistryMutationResult:
        """Transition experiment to ROLLED_BACK (100% control arm) under optimistic lock."""
        current = self.get_experiment(exp_key)
        if current is None:
            raise StaleVersionConflictError(exp_key, expected_version, 0)
        if current.version != expected_version:
            raise StaleVersionConflictError(exp_key, expected_version, current.version)

        rolled_arms = [
            {
                "arm_id": current.control_arm,
                "slot_start": 0,
                "slot_end": 10000,
                "target_ratio": 1.0,
                "strategy": "control_rollback",
            }
        ]
        return self.publish_experiment(
            spec={
                "exp_key": exp_key,
                "status": STATUS_ROLLED_BACK,
                "arms": rolled_arms,
            },
            expected_version=expected_version,
            reason=reason,
        )

    def rollback_experiment(self, exp_key: str, expected_version: int) -> RegistryMutationResult:
        """Manual control-arm rollback entry point enforcing expected_version."""
        return self.trip_and_rollback(exp_key, expected_version, reason=REASON_MANUAL_ROLLBACK)

    def list_invalidation_events(self, limit: int = 50) -> list[ConfigInvalidationEvent]:
        """Return historical config_hash invalidation events from SQLite WAL."""
        with self.store.read_conn() as conn:
            rows = conn.execute(
                """
                SELECT exp_key, old_config_hash, new_config_hash, trigger_reason, new_version, emitted_at_utc
                FROM blade_invalidation_events
                ORDER BY event_id DESC
                LIMIT ?
                """,
                (int(limit),),
            ).fetchall()
        return [
            ConfigInvalidationEvent(
                exp_key=str(r["exp_key"]),
                old_config_hash=str(r["old_config_hash"]),
                new_config_hash=str(r["new_config_hash"]),
                trigger_reason=str(r["trigger_reason"]),
                new_version=int(r["new_version"]),
                emitted_at_utc=str(r["emitted_at_utc"]),
            )
            for r in rows
        ]
