"""Unit tests for refund_spike_watch subpackage."""

from __future__ import annotations

import math
import unittest

from travel_ab_governor.flight_epoch_store.contracts import LayerEpochRecord
from travel_ab_governor.ratio_srm_checker import RatioSrmCheckerService
from travel_ab_governor.refund_spike_watch import RefundSpikeWatchService
from travel_ab_governor.trip_hash_assigner import ArmWeightSpec


def _make_epoch() -> LayerEpochRecord:
    return LayerEpochRecord(
        epoch_id="ep-ref-1",
        layer_id="flight_recall_layer",
        domain_id="core_booking_domain",
        layer_salt="salt-ref",
        status="ACTIVE",
        effective_from="2026-12-01T00:00:00Z",
        effective_to="2026-12-15T00:00:00Z",
        arms=(
            ArmWeightSpec("control", 0.5, is_control=True),
            ArmWeightSpec("treat_a", 0.25),
            ArmWeightSpec("treat_b", 0.25),
        ),
        epoch_digest="dig-1",
        lock_version=1,
    )


class TestRefundSpikeWatch(unittest.TestCase):
    def setUp(self) -> None:
        self.srm = RatioSrmCheckerService(variance_eps=1e-9)
        self.watch = RefundSpikeWatchService(
            self.srm,
            z_warn=2.0,
            z_breach=3.0,
            absolute_rate_cap=0.25,
            min_arm_bookings=20,
            log_odds_clip=500.0,
        )
        self.epoch = _make_epoch()

    def test_refund_spike_breach_detected_for_surging_arm(self) -> None:
        rep = self.watch.inspect_epoch_refunds(
            self.epoch,
            {
                "control": {"bookings": 400, "refunds": 20, "order_amounts_cny": [1200.0, 1250.0]},
                "treat_a": {"bookings": 350, "refunds": 110, "order_amounts_cny": [1100.0, 1110.0]},
                "treat_b": {"bookings": 350, "refunds": 19, "order_amounts_cny": [1300.0, 1320.0]},
            },
        )
        self.assertTrue(rep.breach_detected)
        self.assertEqual(rep.highest_severity, "BREACH")
        self.assertEqual(rep.breached_arms, ("treat_a",))

    def test_zero_booking_arm_and_zero_control_safe(self) -> None:
        """Zero bookings on treatment or control avoids ZeroDivisionError."""
        rep = self.watch.inspect_epoch_refunds(
            self.epoch,
            {
                "control": {"bookings": 400, "refunds": 20, "order_amounts_cny": []},
                "treat_a": {"bookings": 0, "refunds": 0, "order_amounts_cny": []},
                "treat_b": {"bookings": 200, "refunds": 10, "order_amounts_cny": []},
            },
        )
        self.assertIn("ZERO_BOOKING_ARM", rep.reason_codes)
        self.assertFalse(rep.breach_detected)

        zero_ctrl = self.watch.inspect_epoch_refunds(
            self.epoch,
            {
                "control": {"bookings": 0, "refunds": 0},
                "treat_a": {"bookings": 50, "refunds": 5},
            },
        )
        self.assertIn("ZERO_CONTROL_BOOKINGS", zero_ctrl.reason_codes)

    def test_stabilized_log_odds_ratio_handles_all_zero_refunds(self) -> None:
        """Haldane-Anscombe smoothing avoids log(0) and keeps log-odds finite."""
        lor = self.watch.compute_log_odds_ratio(0, 100, 0, 100)
        self.assertFalse(math.isnan(lor))
        self.assertFalse(math.isinf(lor))
        self.assertAlmostEqual(lor, 0.0, places=6)

    def test_welford_order_amount_dispersion_attached_to_assessments(self) -> None:
        """High-offset and constant order amounts yield finite Welford std."""
        rep = self.watch.inspect_epoch_refunds(
            self.epoch,
            {
                "control": {"bookings": 100, "refunds": 5, "order_amounts_cny": [100520.0, 100521.0, 100519.0]},
                "treat_a": {"bookings": 100, "refunds": 6, "order_amounts_cny": [100400.0, 100400.0]},
                "treat_b": {"bookings": 100, "refunds": 5, "order_amounts_cny": [1500.0]},
            },
        )
        by_arm = {a.arm_id: a for a in rep.assessments}
        self.assertAlmostEqual(by_arm["control"].amount_mean_cny, 100520.0, places=4)
        self.assertGreater(by_arm["treat_a"].amount_std_cny, 0.0)

    def test_below_min_bookings_does_not_trigger_false_breach(self) -> None:
        rep = self.watch.inspect_epoch_refunds(
            self.epoch,
            {
                "control": {"bookings": 400, "refunds": 20},
                "treat_a": {"bookings": 4, "refunds": 3},
                "treat_b": {"bookings": 300, "refunds": 15},
            },
        )
        self.assertFalse(rep.breach_detected)
        by_arm = {a.arm_id: a for a in rep.assessments}
        self.assertIn("BELOW_MIN_BOOKINGS", by_arm["treat_a"].reason_codes)

    def test_moderate_elevation_triggers_warn_without_breach(self) -> None:
        rep = self.watch.inspect_epoch_refunds(
            self.epoch,
            {
                "control": {"bookings": 500, "refunds": 25},
                "treat_a": {"bookings": 500, "refunds": 43},
                "treat_b": {"bookings": 500, "refunds": 26},
            },
        )
        self.assertFalse(rep.breach_detected)
        self.assertEqual(rep.highest_severity, "WARN")


if __name__ == "__main__":
    unittest.main()
