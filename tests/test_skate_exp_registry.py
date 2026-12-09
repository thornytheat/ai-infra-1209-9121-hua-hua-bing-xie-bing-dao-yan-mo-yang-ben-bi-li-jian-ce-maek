"""Unit tests for SQLite WAL optimistic-lock experiment registry and invalidation broadcast."""

from __future__ import annotations

from pathlib import Path
import tempfile
import unittest

from skate_blade_ab.blade_ab_ledger import BladeAbLedgerService
from skate_blade_ab.edgebite_breaker_gate import (
    ArmReworkTelemetry,
    EdgeBiteBreakerGateService,
)
from skate_blade_ab.hollow_mutex_matrix import (
    HollowMutexMatrixService,
    MutexCandidateInput,
)
from skate_blade_ab.rink_wal_store import RinkWalStore
from skate_blade_ab.skate_exp_registry import (
    SkateExpRegistryService,
    StaleVersionConflictError,
)


def _exp_spec(exp_key: str = "exp_roh_v3", priority: int = 90) -> dict[str, object]:
    return {
        "exp_key": exp_key,
        "layer_id": "roh_hollow_layer",
        "mutex_domain": "blade_geometry_mutex",
        "priority_rank": priority,
        "specificity_score": 20,
        "status": "ACTIVE",
        "exp_start_utc": "2026-01-01T00:00:00Z",
        "exp_end_utc": "2027-01-01T00:00:00Z",
        "control_arm": "ctrl_roh",
        "arms": [
            {"arm_id": "ctrl_roh", "slot_start": 0, "slot_end": 5000, "target_ratio": 0.5, "strategy": "fixed"},
            {"arm_id": "trt_roh", "slot_start": 5000, "slot_end": 10000, "target_ratio": 0.5, "strategy": "adaptive"},
        ],
    }


class TestSkateExpRegistry(unittest.TestCase):
    def test_publish_creates_v1_and_updates_monotonically(self) -> None:
        reg = SkateExpRegistryService()
        r1 = reg.publish_experiment(_exp_spec(), expected_version=0)
        self.assertEqual(r1.experiment.version, 1)
        self.assertEqual(r1.experiment.status, "ACTIVE")

        r2 = reg.publish_experiment(_exp_spec(priority=95), expected_version=1)
        self.assertEqual(r2.experiment.version, 2)
        self.assertEqual(r2.experiment.priority_rank, 95)
        self.assertNotEqual(r1.experiment.config_hash, r2.experiment.config_hash)

    def test_stale_version_rejected_without_overwriting(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            store = RinkWalStore(Path(tmpdir) / "registry.sqlite")
            try:
                reg = SkateExpRegistryService(store=store)
                reg.publish_experiment(_exp_spec(priority=80), expected_version=0)
                reg.publish_experiment(_exp_spec(priority=95), expected_version=1)

                with self.assertRaises(StaleVersionConflictError) as ctx:
                    reg.publish_experiment(_exp_spec(priority=10), expected_version=1)
                self.assertEqual(ctx.exception.expected_version, 1)
                self.assertEqual(ctx.exception.actual_version, 2)

                stored = reg.get_experiment("exp_roh_v3")
                assert stored is not None
                self.assertEqual(stored.version, 2)
                self.assertEqual(stored.priority_rank, 95)
            finally:
                store.close()

    def test_trip_and_rollback_shifts_all_slots_to_control(self) -> None:
        reg = SkateExpRegistryService()
        reg.publish_experiment(_exp_spec(), expected_version=0)
        rolled = reg.trip_and_rollback("exp_roh_v3", expected_version=1)
        self.assertEqual(rolled.experiment.version, 2)
        self.assertEqual(rolled.experiment.status, "ROLLED_BACK")
        self.assertEqual(len(rolled.experiment.arms), 1)
        self.assertEqual(rolled.experiment.arms[0]["arm_id"], "ctrl_roh")
        self.assertEqual(rolled.experiment.arms[0]["slot_end"], 10000)

    def test_config_hash_invalidation_broadcasts_to_all_three_consumers(self) -> None:
        store = RinkWalStore(":memory:")
        mutex = HollowMutexMatrixService()
        breaker = EdgeBiteBreakerGateService()
        ledger = BladeAbLedgerService(store=store)
        reg = SkateExpRegistryService(
            store=store,
            mutex_service=mutex,
            breaker_service=breaker,
            ledger_service=ledger,
        )

        r1 = reg.publish_experiment(_exp_spec(), expected_version=0)
        h1 = r1.global_config_hash

        # Warm caches on h1
        cand = MutexCandidateInput(
            request_id="req-1",
            exp_key="exp_roh_v3",
            layer_id="roh_hollow_layer",
            mutex_domain="blade_geometry_mutex",
            priority_rank=90,
            specificity_score=20,
            arm_id="trt_roh",
            strategy="adaptive",
            slot=6000,
            version=1,
            config_hash=h1,
        )
        mutex.arbitrate("req-1", [cand], config_hash=h1)
        breaker.evaluate_arm(
            "exp_roh_v3",
            ArmReworkTelemetry("trt_roh", 100, 2),
            ArmReworkTelemetry("ctrl_roh", 100, 2, is_control=True),
            config_hash=h1,
        )
        self.assertEqual(mutex.cache_stats()["cached_entries"], 1)
        self.assertEqual(breaker.cache_stats()["cached_verdicts"], 1)

        r2 = reg.trip_and_rollback("exp_roh_v3", expected_version=1)
        self.assertEqual(
            set(r2.invalidation_event.notified_targets),
            {"hollow_mutex_matrix", "edgebite_breaker_gate", "blade_ab_ledger"},
        )
        self.assertEqual(mutex.cache_stats()["cached_entries"], 0)
        self.assertEqual(breaker.cache_stats()["cached_verdicts"], 0)
        self.assertEqual(mutex.cache_stats()["active_config_hash"], r2.global_config_hash)
        self.assertEqual(breaker.cache_stats()["active_config_hash"], r2.global_config_hash)
        self.assertEqual(ledger.cache_stats()["active_config_hash"], r2.global_config_hash)

    def test_invalidation_events_persisted_in_wal_table(self) -> None:
        reg = SkateExpRegistryService()
        reg.publish_experiment(_exp_spec(), expected_version=0)
        reg.rollback_experiment("exp_roh_v3", expected_version=1)
        events = reg.list_invalidation_events()
        self.assertEqual(len(events), 2)
        self.assertEqual(events[0].trigger_reason, "MANUAL_CONTROL_ROLLBACK")
        self.assertEqual(events[1].trigger_reason, "EXPERIMENT_PUBLISHED")

    def test_seed_if_absent_does_not_clobber_existing_version(self) -> None:
        reg = SkateExpRegistryService()
        inserted = reg.seed_if_absent(_exp_spec(priority=90))
        self.assertTrue(inserted)
        reg.publish_experiment(_exp_spec(priority=99), expected_version=1)
        inserted_again = reg.seed_if_absent(_exp_spec(priority=50))
        self.assertFalse(inserted_again)
        rec = reg.get_experiment("exp_roh_v3")
        assert rec is not None
        self.assertEqual(rec.version, 2)
        self.assertEqual(rec.priority_rank, 99)
