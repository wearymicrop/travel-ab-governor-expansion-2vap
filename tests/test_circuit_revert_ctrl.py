"""Unit tests for circuit_revert_ctrl subpackage ( and )."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from travel_ab_governor.circuit_revert_ctrl import CircuitRevertCtrlService
from travel_ab_governor.core import AbEpochStore, StaleEpochVersionError
from travel_ab_governor.flight_epoch_store import FlightEpochStoreService
from travel_ab_governor.ratio_srm_checker import RatioSrmCheckerService
from travel_ab_governor.refund_spike_watch import RefundSpikeWatchService
from travel_ab_governor.trip_hash_assigner import TripHashAssignerService


class TestCircuitRevertCtrl(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.store = AbEpochStore(Path(self._tmp.name) / "breaker.db")
        self.epochs = FlightEpochStoreService(self.store)
        self.hasher = TripHashAssignerService(10000)
        self.srm = RatioSrmCheckerService(p_value_alpha=0.001, min_total_exposures=30)
        self.watch = RefundSpikeWatchService(self.srm, z_warn=2.0, z_breach=3.0, min_arm_bookings=20)
        self.breaker = CircuitRevertCtrlService(self.epochs, auto_revert_on_srm=True, auto_revert_on_refund=True)

        self.epoch = self.epochs.register_epoch(
            epoch_id="ep-brk-1",
            layer_id="flight_recall_layer",
            domain_id="core_booking_domain",
            layer_salt="salt-brk",
            status="ACTIVE",
            effective_from="2026-12-01T00:00:00Z",
            effective_to="2026-12-15T00:00:00Z",
            arms=[
                {"arm_id": "control", "weight": 0.5, "is_control": True},
                {"arm_id": "treat_a", "weight": 0.5, "is_control": False},
            ],
        )
        self.plan = self.hasher.build_plan(self.epoch.layer_id, self.epoch.layer_salt, self.epoch.arms)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_healthy_signals_keep_epoch_active(self) -> None:
        srm_rep = self.srm.check_srm(
            epoch_id=self.epoch.epoch_id,
            plan=self.plan,
            observed_counts={"control": 200, "treat_a": 202},
        )
        ref_rep = self.watch.inspect_epoch_refunds(
            self.epoch,
            {"control": {"bookings": 200, "refunds": 10}, "treat_a": {"bookings": 200, "refunds": 11}},
        )
        ticket = self.breaker.evaluate_and_revert(
            self.epoch.epoch_id,
            expected_lock=self.epoch.lock_version,
            srm_report=srm_rep,
            refund_report=ref_rep,
        )
        self.assertIsNone(ticket)
        ep_after = self.epochs.get_epoch(self.epoch.epoch_id)
        assert ep_after is not None
        self.assertEqual(ep_after.status, "ACTIVE")

    def test_refund_breach_takes_priority_over_srm_breach(self) -> None:
        srm_rep = self.srm.check_srm(
            epoch_id=self.epoch.epoch_id,
            plan=self.plan,
            observed_counts={"control": 400, "treat_a": 50},
        )
        ref_rep = self.watch.inspect_epoch_refunds(
            self.epoch,
            {"control": {"bookings": 300, "refunds": 12}, "treat_a": {"bookings": 300, "refunds": 96}},
        )
        decision = self.breaker.evaluate(self.epoch, srm_report=srm_rep, refund_report=ref_rep)
        self.assertTrue(decision.should_revert)
        self.assertEqual(decision.priority_rank, 1)
        self.assertTrue(decision.trigger_reason.startswith("REFUND_SPIKE_BREACH:"))

    def test_srm_breach_triggers_atomic_revert_and_invalidates_plan_cache(self) -> None:
        """Reverting an epoch invalidates active cached plans in AbEpochStore."""
        self.store.put_cached_plan(
            plan_key="active_ortho_grid",
            plan_digest="dig-old",
            layer_id="all_layers",
            plan_json="{}",
        )
        srm_rep = self.srm.check_srm(
            epoch_id=self.epoch.epoch_id,
            plan=self.plan,
            observed_counts={"control": 420, "treat_a": 80},
        )
        ticket = self.breaker.evaluate_and_revert(
            self.epoch.epoch_id,
            expected_lock=self.epoch.lock_version,
            srm_report=srm_rep,
        )
        assert ticket is not None
        self.assertEqual(ticket.new_status, "REVERTED")
        self.assertEqual(ticket.invalidated_plans, 1)
        self.assertIsNone(self.store.get_cached_plan("active_ortho_grid", "dig-old"))

    def test_stale_lock_version_rejected_during_revert(self) -> None:
        """Concurrent revert with stale lock_version raises StaleEpochVersionError."""
        srm_rep = self.srm.check_srm(
            epoch_id=self.epoch.epoch_id,
            plan=self.plan,
            observed_counts={"control": 420, "treat_a": 80},
        )
        with self.assertRaises(StaleEpochVersionError):
            self.breaker.evaluate_and_revert(
                self.epoch.epoch_id,
                expected_lock=999,
                srm_report=srm_rep,
            )

    def test_already_reverted_epoch_is_idempotent_no_op(self) -> None:
        srm_rep = self.srm.check_srm(
            epoch_id=self.epoch.epoch_id,
            plan=self.plan,
            observed_counts={"control": 420, "treat_a": 80},
        )
        first = self.breaker.evaluate_and_revert(
            self.epoch.epoch_id,
            expected_lock=self.epoch.lock_version,
            srm_report=srm_rep,
        )
        assert first is not None
        second = self.breaker.evaluate_and_revert(
            self.epoch.epoch_id,
            expected_lock=first.lock_version,
            srm_report=srm_rep,
        )
        self.assertIsNone(second)

    def test_missing_epoch_raises_key_error(self) -> None:
        with self.assertRaises(KeyError):
            self.breaker.evaluate_and_revert("nonexistent-epoch", expected_lock=1)

    def test_hysteresis_streak_opens_circuit_after_consecutive_warns(self) -> None:
        out = self.breaker.evaluate_with_hysteresis(
            self.epoch,
            ["NONE", "WARN", "WARN", "WARN"],
            required_consecutive_warns=3,
        )
        self.assertTrue(out["should_revert"])
        self.assertEqual(out["warn_streak"], 3)
        self.assertIn("CONSECUTIVE_WARN_STREAK:3", str(out["trigger_reason"]))


if __name__ == "__main__":
    unittest.main()
