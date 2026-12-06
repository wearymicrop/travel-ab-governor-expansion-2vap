"""Unit tests for flight_epoch_store subpackage ( and )."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from travel_ab_governor.core import AbEpochStore, StaleEpochVersionError
from travel_ab_governor.flight_epoch_store import FlightEpochStoreService


class TestFlightEpochStore(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.store = AbEpochStore(Path(self._tmp.name) / "epochs.db")
        self.svc = FlightEpochStoreService(self.store)
        self.arms = [
            {"arm_id": "control", "weight": 0.5, "is_control": True},
            {"arm_id": "treat", "weight": 0.5, "is_control": False},
        ]

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_register_and_query_active_epoch(self) -> None:
        ep = self.svc.register_epoch(
            epoch_id="ep-1",
            layer_id="flight_recall_layer",
            domain_id="core_booking_domain",
            layer_salt="salt-1",
            status="ACTIVE",
            effective_from="2026-12-01T00:00:00Z",
            effective_to="2026-12-15T00:00:00Z",
            arms=self.arms,
        )
        active = self.svc.get_active_epochs()
        self.assertEqual(len(active), 1)
        self.assertEqual(active[0].epoch_digest, ep.epoch_digest)

    def test_adjacent_half_open_epoch_windows_allowed(self) -> None:
        """Half-open boundaries [t0, t1) and [t1, t2) do not overlap."""
        self.svc.register_epoch(
            epoch_id="ep-1",
            layer_id="flight_recall_layer",
            domain_id="core_booking_domain",
            layer_salt="salt-1",
            status="ACTIVE",
            effective_from="2026-12-01T00:00:00Z",
            effective_to="2026-12-15T00:00:00Z",
            arms=self.arms,
        )
        ep2 = self.svc.register_epoch(
            epoch_id="ep-2",
            layer_id="flight_recall_layer",
            domain_id="core_booking_domain",
            layer_salt="salt-2",
            status="STAGED",
            effective_from="2026-12-15T00:00:00Z",
            effective_to="2027-01-01T00:00:00Z",
            arms=self.arms,
        )
        self.assertEqual(ep2.epoch_id, "ep-2")
        self.assertEqual(self.svc.audit_window_overlaps("flight_recall_layer"), [])

    def test_overlapping_epoch_windows_rejected(self) -> None:
        """Overlapping UTC intervals in the same layer raise EPOCH_WINDOW_OVERLAP."""
        self.svc.register_epoch(
            epoch_id="ep-1",
            layer_id="hotel_bundle_layer",
            domain_id="core_booking_domain",
            layer_salt="salt-h1",
            status="ACTIVE",
            effective_from="2026-12-01T00:00:00Z",
            effective_to="2026-12-20T00:00:00Z",
            arms=self.arms,
        )
        with self.assertRaises(ValueError) as ctx:
            self.svc.register_epoch(
                epoch_id="ep-2",
                layer_id="hotel_bundle_layer",
                domain_id="core_booking_domain",
                layer_salt="salt-h2",
                status="STAGED",
                effective_from="2026-12-10T00:00:00Z",
                effective_to="2026-12-30T00:00:00Z",
                arms=self.arms,
            )
        self.assertIn("EPOCH_WINDOW_OVERLAP", str(ctx.exception))

    def test_stale_lock_version_rejected_on_advance(self) -> None:
        """Stale expected_lock fails with StaleEpochVersionError without overwriting."""
        self.svc.register_epoch(
            epoch_id="ep-1",
            layer_id="flight_recall_layer",
            domain_id="core_booking_domain",
            layer_salt="salt-1",
            status="ACTIVE",
            effective_from="2026-12-01T00:00:00Z",
            effective_to="2026-12-15T00:00:00Z",
            arms=self.arms,
        )
        self.svc.register_epoch(
            epoch_id="ep-2",
            layer_id="flight_recall_layer",
            domain_id="core_booking_domain",
            layer_salt="salt-2",
            status="STAGED",
            effective_from="2026-12-15T00:00:00Z",
            effective_to="2027-01-01T00:00:00Z",
            arms=self.arms,
        )
        with self.assertRaises(StaleEpochVersionError):
            self.svc.advance_epoch("ep-2", expected_lock=99)
        ep1 = self.svc.get_epoch("ep-1")
        assert ep1 is not None
        self.assertEqual(ep1.status, "ACTIVE")

    def test_atomic_advance_retires_prior_active_epoch(self) -> None:
        """Atomic CAS advance moves prior ACTIVE epoch to RETIRED."""
        self.svc.register_epoch(
            epoch_id="ep-1",
            layer_id="flight_recall_layer",
            domain_id="core_booking_domain",
            layer_salt="salt-1",
            status="ACTIVE",
            effective_from="2026-12-01T00:00:00Z",
            effective_to="2026-12-15T00:00:00Z",
            arms=self.arms,
        )
        ep2 = self.svc.register_epoch(
            epoch_id="ep-2",
            layer_id="flight_recall_layer",
            domain_id="core_booking_domain",
            layer_salt="salt-2",
            status="STAGED",
            effective_from="2026-12-15T00:00:00Z",
            effective_to="2027-01-01T00:00:00Z",
            arms=self.arms,
        )
        receipt = self.svc.advance_epoch("ep-2", expected_lock=ep2.lock_version)
        self.assertEqual(receipt.new_status, "ACTIVE")
        ep1_after = self.svc.get_epoch("ep-1")
        assert ep1_after is not None
        self.assertEqual(ep1_after.status, "RETIRED")

    def test_missing_control_arm_rejected(self) -> None:
        with self.assertRaises(ValueError) as ctx:
            self.svc.register_epoch(
                epoch_id="ep-no-ctrl",
                layer_id="flight_recall_layer",
                domain_id="core_booking_domain",
                layer_salt="salt-x",
                status="DRAFT",
                effective_from="2026-12-01T00:00:00Z",
                effective_to="2026-12-15T00:00:00Z",
                arms=[{"arm_id": "t1", "weight": 0.5}, {"arm_id": "t2", "weight": 0.5}],
            )
        self.assertIn("MISSING_CONTROL_ARM", str(ctx.exception))


if __name__ == "__main__":
    unittest.main()
