"""Unit tests for SHA-256 hash-chained ledger, tamper detection, and atomic export."""

from __future__ import annotations

import json
from pathlib import Path
import tempfile
import unittest

from skate_blade_ab.blade_ab_ledger import (
    BladeAbLedgerService,
    GENESIS_PREV_HASH,
    LEDGER_ENTRY_ASSIGNMENT,
    LEDGER_ENTRY_BREAKER_TRIP,
)
from skate_blade_ab.rink_wal_store import RinkWalStore


class TestBladeAbLedger(unittest.TestCase):
    def test_empty_ledger_verifies_valid(self) -> None:
        ledger = BladeAbLedgerService()
        res = ledger.verify_chain()
        self.assertTrue(res.valid)
        self.assertEqual(res.status_code, "LEDGER_EMPTY")
        self.assertEqual(res.head_hash, GENESIS_PREV_HASH)

    def test_hash_chain_links_across_entries(self) -> None:
        ledger = BladeAbLedgerService()
        e1 = ledger.append_entry(LEDGER_ENTRY_ASSIGNMENT, "cfg-1", {"request_id": "r1"})
        e2 = ledger.append_entry(LEDGER_ENTRY_BREAKER_TRIP, "cfg-2", {"cert_id": "CERT-1"})
        self.assertEqual(e1.seq_no, 1)
        self.assertEqual(e1.prev_hash, GENESIS_PREV_HASH)
        self.assertEqual(e2.seq_no, 2)
        self.assertEqual(e2.prev_hash, e1.entry_hash)

        res = ledger.verify_chain()
        self.assertTrue(res.valid)
        self.assertEqual(res.status_code, "LEDGER_CHAIN_VALID")
        self.assertEqual(res.total_entries, 2)
        self.assertEqual(res.head_hash, e2.entry_hash)

    def test_payload_tamper_detected_by_verify_chain(self) -> None:
        store = RinkWalStore(":memory:")
        ledger = BladeAbLedgerService(store=store)
        ledger.append_entry(LEDGER_ENTRY_ASSIGNMENT, "cfg-1", {"request_id": "r1", "arm": "ctrl"})
        ledger.append_entry(LEDGER_ENTRY_ASSIGNMENT, "cfg-1", {"request_id": "r2", "arm": "trt"})

        with store.begin_immediate() as conn:
            conn.execute(
                "UPDATE blade_ledger_entries SET payload_json = ? WHERE seq_no = 1",
                ('{"arm":"trt","request_id":"r1"}',),
            )

        res = ledger.verify_chain()
        self.assertFalse(res.valid)
        self.assertEqual(res.status_code, "TAMPER_HASH_MISMATCH")
        self.assertEqual(res.broken_seq_no, 1)

    def test_broken_prev_hash_link_detected(self) -> None:
        store = RinkWalStore(":memory:")
        ledger = BladeAbLedgerService(store=store)
        ledger.append_entry(LEDGER_ENTRY_ASSIGNMENT, "cfg-1", {"request_id": "r1"})
        ledger.append_entry(LEDGER_ENTRY_ASSIGNMENT, "cfg-1", {"request_id": "r2"})

        with store.begin_immediate() as conn:
            conn.execute(
                "UPDATE blade_ledger_entries SET prev_hash = ? WHERE seq_no = 2",
                ("f" * 64,),
            )

        res = ledger.verify_chain()
        self.assertFalse(res.valid)
        self.assertEqual(res.status_code, "CHAIN_LINK_BROKEN")
        self.assertEqual(res.broken_seq_no, 2)

    def test_config_invalidation_appends_rotation_marker_and_clears_cache(self) -> None:
        ledger = BladeAbLedgerService()
        ledger.append_entry(LEDGER_ENTRY_ASSIGNMENT, "cfg-1", {"request_id": "r1"})
        v1 = ledger.verify_chain(use_cache=True)
        self.assertTrue(v1.valid)
        self.assertTrue(ledger.cache_stats()["summary_cached"])

        had_cache = ledger.invalidate_cache(new_config_hash="cfg-2", reason="BREAKER_TRIP")
        self.assertEqual(had_cache, 1)
        self.assertFalse(ledger.cache_stats()["summary_cached"])
        entries = ledger.list_entries()
        self.assertEqual(len(entries), 2)
        self.assertEqual(entries[1].entry_type, "CONFIG_HASH_ROTATED")

    def test_atomic_json_export_produces_valid_snapshot(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            ledger = BladeAbLedgerService()
            ledger.append_entry(LEDGER_ENTRY_ASSIGNMENT, "cfg-1", {"request_id": "r1"})
            out_file = Path(tmpdir) / "exports" / "ledger_snap.json"
            snap = ledger.export_snapshot_atomic(out_file)
            self.assertEqual(snap.entries_exported, 1)
            self.assertTrue(out_file.is_file())
            loaded = json.loads(out_file.read_text(encoding="utf-8"))
            self.assertTrue(loaded["verification"]["valid"])
            self.assertEqual(len(loaded["entries"]), 1)
            leftover_tmps = [p for p in out_file.parent.iterdir() if p.name.endswith(".tmp")]
            self.assertEqual(leftover_tmps, [])
