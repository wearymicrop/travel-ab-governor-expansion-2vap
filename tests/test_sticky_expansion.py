"""Regression tests for sticky pure-expansion retention, migration audit, and invalidation."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from travel_ab_governor.core import AbEpochStore
from travel_ab_governor.flight_epoch_store import FlightEpochStoreService
from travel_ab_governor.layer_ortho_grid import BookingTrafficRequest, LayerOrthoGridService
from travel_ab_governor.trip_hash_assigner import ArmWeightSpec, TripHashAssignerService


PRE_ARMS = [
    {"arm_id": "control", "weight": 0.4, "is_control": True},
    {"arm_id": "A", "weight": 0.2, "is_control": False},
    {"arm_id": "B", "weight": 0.4, "is_control": False},
]
SUCC_ARMS = [
    {"arm_id": "control", "weight": 0.6, "is_control": True},
    {"arm_id": "A", "weight": 0.3, "is_control": False},
    {"arm_id": "B", "weight": 0.1, "is_control": False},
]


class _GridHarness(unittest.TestCase):
    code_version = "2026.12.02"

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.store = AbEpochStore(Path(self._tmp.name) / "grid.db")
        self.epochs = FlightEpochStoreService(self.store)
        self.hasher = TripHashAssignerService(total_slots=10000)
        self.grid = LayerOrthoGridService(
            self.store, self.epochs, self.hasher, {"code_version": self.code_version}
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _seed_pair(self, succ_arms: list[dict] | None = None, layer_id: str = "L") -> None:
        self.epochs.register_epoch(
            epoch_id="ep-v1", layer_id=layer_id, domain_id="d", layer_salt="s", status="ACTIVE",
            effective_from="2026-12-01T00:00:00Z", effective_to="2026-12-15T00:00:00Z", arms=PRE_ARMS,
        )
        self.epochs.register_epoch(
            epoch_id="ep-v2", layer_id=layer_id, domain_id="d", layer_salt="s", status="STAGED",
            effective_from="2026-12-15T00:00:00Z", effective_to="2027-01-01T00:00:00Z",
            arms=succ_arms or SUCC_ARMS,
        )
        self.epochs.advance_epoch("ep-v2", 1)
        self.grid.record_code_version("ep-v1")
        self.grid.record_code_version("ep-v2")

    def _req(self, uid: str, ts: str = "2026-12-16T00:00:00Z", rid: str = "R") -> BookingTrafficRequest:
        return BookingTrafficRequest(rid, uid, "SHA-PEK", "economy", ts)

    def _decision(self, uid: str, ts: str = "2026-12-16T00:00:00Z", rid: str = "R"):
        snap = self.grid.route_request(self._req(uid, ts, rid))
        return next(d for d in snap.decisions if d.layer_id == "L")

    def _outflow_users(self, n: int = 200) -> list[str]:
        old = self.hasher.build_plan(
            "L", "s", (ArmWeightSpec("control", .4, True), ArmWeightSpec("A", .2), ArmWeightSpec("B", .4))
        )
        new = self.hasher.build_plan(
            "L", "s", (ArmWeightSpec("control", .6, True), ArmWeightSpec("A", .3), ArmWeightSpec("B", .1))
        )
        out = []
        i = 0
        while len(out) < n and i < 200000:
            uid = f"U-{i}"
            if self.hasher.assign_unit(uid, old).arm_id == "A" and self.hasher.assign_unit(uid, new).arm_id != "A":
                out.append(uid)
            i += 1
        return out


class TestStickyExpansionRetention(_GridHarness):
    def test_expanded_arm_users_never_flow_out_on_pure_expansion(self) -> None:
        """原命中扩量臂的用户在单纯扩量周期内不得反向流出去他臂。"""
        self._seed_pair()
        assessment = self.grid.assess_expansion("ep-v1", "ep-v2")
        self.assertTrue(assessment.pure_expansion)
        self.assertIn("A", assessment.expanded_arms)
        users = self._outflow_users(150)
        for uid in users:
            dec = self._decision(uid)
            self.assertEqual(dec.arm_id, "A")
            self.assertEqual(dec.retention_kind, "PURE_EXPANSION_STICKY")
            self.assertEqual(dec.retained_from_epoch_id, "ep-v1")

    def test_sticky_retention_survives_repeat_requests_via_pin(self) -> None:
        self._seed_pair()
        uid = self._outflow_users(1)[0]
        first = self._decision(uid)
        self.assertEqual(first.arm_id, "A")
        pin = self.store.get_sticky_pin("L", uid)
        self.assertIsNotNone(pin)
        second = self._decision(uid, rid="R2")
        self.assertEqual(second.arm_id, "A")
        self.assertEqual(second.retention_kind, "PURE_EXPANSION_STICKY")

    def test_cross_arm_migration_records_are_immutable_and_complete(self) -> None:
        """跨臂迁移记录完整留痕且不可被删改。"""
        self._seed_pair()
        users = self._outflow_users(30)
        for uid in users:
            self._decision(uid)
        rows = self.grid.fetch_migrations(layer_id="L", limit=500)
        self.assertGreater(len(rows), 0)
        for m in rows:
            self.assertEqual(m.migration_kind, "PURE_EXPANSION_STICKY")
            self.assertEqual(m.from_arm_id, "A")
            self.assertEqual(m.to_arm_id, "A")
            self.assertEqual(m.from_epoch_id, "ep-v1")
        # Ledger rows are append-only: UPDATE/DELETE must be rejected at the storage layer.
        import sqlite3

        with self.assertRaises(sqlite3.IntegrityError) as ctx:
            with sqlite3.connect(self.store.sqlite_file) as db:
                db.execute("DELETE FROM ab_cross_arm_migration_ledger")
        self.assertIn("MIGRATION_LEDGER_IMMUTABLE", str(ctx.exception))
        with self.assertRaises(sqlite3.IntegrityError):
            with sqlite3.connect(self.store.sqlite_file) as db:
                db.execute("UPDATE ab_cross_arm_migration_ledger SET to_arm_id = 'B'")

    def test_no_migration_logged_when_user_not_crossing_arm_boundary(self) -> None:
        """Only genuine boundary-crossing users are audited; unaffected users produce no records."""
        self._seed_pair()
        old = self.hasher.build_plan(
            "L", "s", (ArmWeightSpec("control", .4, True), ArmWeightSpec("A", .2), ArmWeightSpec("B", .4))
        )
        new = self.hasher.build_plan(
            "L", "s", (ArmWeightSpec("control", .6, True), ArmWeightSpec("A", .3), ArmWeightSpec("B", .1))
        )
        for i in range(2000):
            uid = f"STABLE-{i}"
            if self.hasher.assign_unit(uid, old).arm_id == "B" and self.hasher.assign_unit(uid, new).arm_id == "B":
                self._decision(uid)
        self.assertEqual(self.grid.fetch_migrations(layer_id="L", limit=500), [])


class TestInvalidationForcesStrictRecompute(_GridHarness):
    def test_revert_purges_pins_and_forces_control(self) -> None:
        """熔断回切后旧计划失效，原留桶用户回落对照组并留痕。"""
        self._seed_pair()
        uid = self._outflow_users(1)[0]
        self._decision(uid)
        self.assertIsNotNone(self.store.get_sticky_pin("L", uid))

        ep = self.epochs.get_epoch("ep-v2")
        self.epochs.revert_epoch("ep-v2", ep.lock_version, "REFUND_SPIKE_BREACH")
        dec = self._decision(uid, rid="R-REV")
        self.assertTrue(dec.reverted_fallback)
        self.assertTrue(dec.is_control)
        self.assertEqual(dec.arm_id, "control")
        self.assertIsNone(self.store.get_sticky_pin("L", uid))
        kinds = {m.migration_kind for m in self.grid.fetch_migrations(layer_id="L", limit=500)}
        self.assertIn("REVERTED_CONTROL", kinds)

    def test_out_of_window_request_falls_back_to_control(self) -> None:
        """周期越界后旧计划失效，请求直接回落对照组。"""
        self._seed_pair()
        dec = self._decision(self._outflow_users(1)[0], ts="2027-02-01T00:00:00Z")
        self.assertTrue(dec.is_control)
        self.assertEqual(dec.arm_id, "control")
        self.assertEqual(dec.fallback_cause, "OUT_OF_WINDOW")

    def test_code_version_push_blocks_retention(self) -> None:
        """推版（代码版本变化）后不按纯扩量保留，旧留桶计划失效重算。"""
        self._seed_pair()
        assessment = self.grid.assess_expansion("ep-v1", "ep-v2", code_version_changed=True)
        self.assertFalse(assessment.pure_expansion)
        self.assertIn("CODE_VERSION_CHANGED", assessment.reason)
        uid = self._outflow_users(1)[0]
        dec = self._decision(uid)
        self.assertEqual(dec.retention_kind, "NONE")
        self.assertEqual(self.store.get_sticky_pin("L", uid), None)

    def test_arm_removal_blocks_retention(self) -> None:
        """非单纯扩量（移除臂）不得保留旧臂。"""
        self._seed_pair(succ_arms=[
            {"arm_id": "control", "weight": 0.6, "is_control": True},
            {"arm_id": "C", "weight": 0.4, "is_control": False},
        ])
        assessment = self.grid.assess_expansion("ep-v1", "ep-v2")
        self.assertFalse(assessment.pure_expansion)
        self.assertIn("ARMS_REMOVED", assessment.reason)

    def test_non_expansion_push_purges_previous_pins(self) -> None:
        """推一个新周期若不再是纯扩量，旧留桶计划必须失效清针并留痕重算。"""
        self._seed_pair()
        uid = self._outflow_users(1)[0]
        self._decision(uid)
        self.assertIsNotNone(self.store.get_sticky_pin("L", uid))

        self.epochs.register_epoch(
            epoch_id="ep-v3", layer_id="L", domain_id="d", layer_salt="s", status="STAGED",
            effective_from="2027-01-01T00:00:00Z", effective_to="2027-02-01T00:00:00Z",
            arms=[{"arm_id": "control", "weight": 0.5, "is_control": True},
                  {"arm_id": "C", "weight": 0.5, "is_control": False}],
        )
        self.epochs.advance_epoch("ep-v3", 1)
        self.grid.record_code_version("ep-v3")
        dec = self._decision(uid, ts="2027-01-05T00:00:00Z")
        self.assertIsNone(self.store.get_sticky_pin("L", uid))
        self.assertEqual(dec.retention_kind, "NONE")
        kinds = {m.migration_kind for m in self.grid.fetch_migrations(layer_id="L", limit=500)}
        self.assertIn("PIN_INVALIDATED_STRICT", kinds)


if __name__ == "__main__":
    unittest.main()
