"""Unit tests for layer_ortho_grid subpackage ( and )."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from travel_ab_governor.core import AbEpochStore
from travel_ab_governor.flight_epoch_store import FlightEpochStoreService
from travel_ab_governor.layer_ortho_grid import BookingTrafficRequest, LayerOrthoGridService
from travel_ab_governor.trip_hash_assigner import TripHashAssignerService


class TestLayerOrthoGrid(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.store = AbEpochStore(Path(self._tmp.name) / "grid.db")
        self.epochs = FlightEpochStoreService(self.store)
        self.hasher = TripHashAssignerService(total_slots=10000)
        self.policy = {"code_version": "2026.12.02", "total_slots": 10000}
        self.grid = LayerOrthoGridService(self.store, self.epochs, self.hasher, self.policy)

        self.epochs.register_epoch(
            epoch_id="ep-f1",
            layer_id="flight_recall_layer",
            domain_id="core_booking_domain",
            layer_salt="salt-f1",
            status="ACTIVE",
            effective_from="2026-12-01T00:00:00Z",
            effective_to="2026-12-15T00:00:00Z",
            arms=[
                {"arm_id": "control", "weight": 0.5, "is_control": True},
                {"arm_id": "semantic_v1", "weight": 0.5, "is_control": False},
            ],
        )
        self.epochs.register_epoch(
            epoch_id="ep-h1",
            layer_id="hotel_bundle_layer",
            domain_id="core_booking_domain",
            layer_salt="salt-h1",
            status="ACTIVE",
            effective_from="2026-12-01T00:00:00Z",
            effective_to="2026-12-15T00:00:00Z",
            arms=[
                {"arm_id": "control", "weight": 0.5, "is_control": True},
                {"arm_id": "bundle_rerank", "weight": 0.5, "is_control": False},
            ],
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_pre_experiment_covariate_fence_blocks_post_exposure_leakage(self) -> None:
        """Post-effective_from bookings and refunds never alter pre-experiment covariates."""
        pre_events = [
            {"event_ts": "2026-11-20T10:00:00Z", "order_amount_cny": 1200.0, "refunded": False},
            {"event_ts": "2026-11-25T10:00:00Z", "order_amount_cny": 1400.0, "refunded": False},
        ]
        req_a = BookingTrafficRequest(
            request_id="R-A",
            corp_user_id="CORP-001",
            route_pair="SHA-PEK",
            cabin_tier="economy",
            request_ts="2026-12-05T09:00:00Z",
            covariate_events=tuple(
                pre_events + [{"event_ts": "2026-12-05T09:05:00Z", "order_amount_cny": 99999.0, "refunded": True}]
            ),
        )
        req_b = BookingTrafficRequest(
            request_id="R-B",
            corp_user_id="CORP-001",
            route_pair="SHA-PEK",
            cabin_tier="economy",
            request_ts="2026-12-05T09:00:00Z",
            covariate_events=tuple(
                pre_events + [{"event_ts": "2026-12-02T01:00:00Z", "order_amount_cny": 100.0, "refunded": True}]
            ),
        )
        snap_a = self.grid.route_request(req_a)
        snap_b = self.grid.route_request(req_b)
        self.assertEqual(snap_a.covariate.pre_order_count, 2)
        self.assertEqual(snap_a.covariate.pre_avg_amount_cny, snap_b.covariate.pre_avg_amount_cny)
        self.assertEqual(snap_a.covariate.pre_refund_rate, snap_b.covariate.pre_refund_rate)
        self.assertEqual(snap_a.covariate.fenced_post_events, 1)

    def test_cached_plan_hit_then_invalidated_on_epoch_advance(self) -> None:
        """Advancing an epoch via WAL invalidates cached routing plan digest."""
        req = BookingTrafficRequest("R-1", "CORP-100", "SHA-PEK", "economy", "2026-12-05T10:00:00Z")
        snap1 = self.grid.route_request(req)
        self.assertFalse(snap1.cache_hit)
        snap2 = self.grid.route_request(req)
        self.assertTrue(snap2.cache_hit)

        ep2 = self.epochs.register_epoch(
            epoch_id="ep-f2",
            layer_id="flight_recall_layer",
            domain_id="core_booking_domain",
            layer_salt="salt-f2",
            status="STAGED",
            effective_from="2026-12-15T00:00:00Z",
            effective_to="2027-01-01T00:00:00Z",
            arms=[
                {"arm_id": "control", "weight": 0.4, "is_control": True},
                {"arm_id": "semantic_v2", "weight": 0.6, "is_control": False},
            ],
        )
        self.epochs.advance_epoch("ep-f2", ep2.lock_version)
        snap3 = self.grid.route_request(req)
        self.assertFalse(snap3.cache_hit)
        self.assertNotEqual(snap3.plan_digest, snap1.plan_digest)

    def test_reverted_layer_routes_100_percent_to_control_fallback(self) -> None:
        ep = self.epochs.get_epoch("ep-f1")
        assert ep is not None
        self.epochs.revert_epoch("ep-f1", ep.lock_version, "REFUND_SPIKE_BREACH")
        req = BookingTrafficRequest("R-REV", "CORP-999", "SZX-PVG", "business", "2026-12-05T10:00:00Z")
        snap = self.grid.route_request(req)
        flight_dec = next(d for d in snap.decisions if d.layer_id == "flight_recall_layer")
        self.assertTrue(flight_dec.reverted_fallback)
        self.assertTrue(flight_dec.is_control)
        self.assertEqual(flight_dec.arm_id, "control")

    def test_mutually_exclusive_domains_isolate_user_to_single_domain(self) -> None:
        self.epochs.register_epoch(
            epoch_id="ep-holiday",
            layer_id="promo_banner_layer",
            domain_id="holiday_promo_domain",
            layer_salt="salt-hol",
            status="ACTIVE",
            effective_from="2026-12-01T00:00:00Z",
            effective_to="2026-12-15T00:00:00Z",
            arms=[{"arm_id": "control", "weight": 0.5, "is_control": True}, {"arm_id": "vip_promo", "weight": 0.5}],
        )
        req = BookingTrafficRequest("R-DM", "CORP-555", "SHA-PEK", "economy", "2026-12-05T10:00:00Z")
        snap = self.grid.route_request(req)
        assigned_domains = {d.domain_id for d in snap.decisions}
        self.assertEqual(assigned_domains, {snap.active_domain_id})

    def test_domain_dag_cycle_detection_rejects_cycle(self) -> None:
        """Cyclic domain inheritance raises ORTHO_DOMAIN_DAG_CYCLE."""
        with self.assertRaises(ValueError) as ctx:
            self.grid.verify_domain_dag([("domain_a", "domain_b"), ("domain_b", "domain_a")])
        self.assertIn("ORTHO_DOMAIN_DAG_CYCLE", str(ctx.exception))

    def test_empty_covariate_events_yields_cold_corp_stratum(self) -> None:
        req = BookingTrafficRequest("R-COLD", "CORP-COLD", "CTU-HGH", "economy", "2026-12-05T10:00:00Z")
        snap = self.grid.route_request(req)
        self.assertEqual(snap.covariate.stratum_tag, "cold_corp")
        self.assertEqual(snap.covariate.pre_order_count, 0)


if __name__ == "__main__":
    unittest.main()
