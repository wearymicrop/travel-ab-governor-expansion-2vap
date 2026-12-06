"""Unit tests for trip_hash_assigner subpackage."""

from __future__ import annotations

import unittest

from travel_ab_governor.trip_hash_assigner import ArmWeightSpec, TripHashAssignerService


class TestTripHashAssigner(unittest.TestCase):
    def setUp(self) -> None:
        self.svc = TripHashAssignerService(total_slots=10000)

    def test_hamilton_largest_remainder_conserves_exact_total_slots(self) -> None:
        """Fractional weights sum strictly to 10000 slots with zero rounding drift."""
        arms = (
            ArmWeightSpec("control", 1.0 / 3.0, is_control=True),
            ArmWeightSpec("treat_a", 1.0 / 3.0),
            ArmWeightSpec("treat_b", 1.0 / 3.0),
        )
        plan = self.svc.build_plan("layer_x", "salt-x", arms)
        self.assertEqual(plan.slot_sum, 10000)
        self.assertEqual(sum(r.slot_count for r in plan.ranges), 10000)
        self.assertEqual(sorted(r.slot_count for r in plan.ranges), [3333, 3333, 3334])

    def test_hamilton_tie_break_is_deterministic_across_runs(self) -> None:
        """Repeated builds yield identical slot boundaries."""
        arms = (
            ArmWeightSpec("control", 0.125, is_control=True),
            ArmWeightSpec("ranker_b", 0.3755),
            ArmWeightSpec("ranker_c", 0.4995),
        )
        p1 = self.svc.build_plan("layer_y", "salt-y", arms)
        p2 = self.svc.build_plan("layer_y", "salt-y", arms)
        self.assertEqual(p1.ranges, p2.ranges)
        self.assertEqual(p1.slot_sum, 10000)

    def test_deterministic_salted_bucketing_same_unit_same_arm(self) -> None:
        plan = self.svc.build_plan(
            "flight_recall_layer",
            "salt-recall-2026",
            (
                ArmWeightSpec("control", 0.5, is_control=True),
                ArmWeightSpec("treat", 0.5),
            ),
        )
        h1 = self.svc.assign_unit("CORP-ACME-001", plan)
        h2 = self.svc.assign_unit("CORP-ACME-001", plan)
        self.assertEqual(h1, h2)
        self.assertGreaterEqual(h1.slot, 0)
        self.assertLess(h1.slot, 10000)

    def test_cross_layer_orthogonality_populates_all_cells(self) -> None:
        plan_a = self.svc.build_plan(
            "layer_a",
            "salt-a",
            (ArmWeightSpec("a0", 0.5, True), ArmWeightSpec("a1", 0.5)),
        )
        plan_b = self.svc.build_plan(
            "layer_b",
            "salt-b",
            (ArmWeightSpec("b0", 0.5, True), ArmWeightSpec("b1", 0.5)),
        )
        units = [f"CORP-{i:04d}" for i in range(120)]
        ortho = self.svc.check_cross_layer_orthogonality(units, plan_a, plan_b)
        self.assertEqual(ortho["distinct_cells_populated"], 4)

    def test_duplicate_arm_id_raises_error(self) -> None:
        with self.assertRaises(ValueError) as ctx:
            self.svc.build_plan(
                "layer_dup",
                "salt",
                (ArmWeightSpec("control", 0.5, True), ArmWeightSpec("control", 0.5)),
            )
        self.assertIn("DUPLICATE_ARM_ID", str(ctx.exception))

    def test_zero_total_weight_rejected(self) -> None:
        with self.assertRaises(ValueError) as ctx:
            self.svc.build_plan(
                "layer_zero",
                "salt",
                (ArmWeightSpec("control", 0.0, True), ArmWeightSpec("treat", 0.0)),
            )
        self.assertIn("ZERO_TOTAL_ARM_WEIGHT", str(ctx.exception))

    def test_empirical_shares_approximate_planned_weights(self) -> None:
        plan = self.svc.build_plan(
            "layer_emp",
            "salt-emp",
            (ArmWeightSpec("control", 0.5, True), ArmWeightSpec("treat", 0.5)),
        )
        shares = self.svc.measure_empirical_shares([f"U-{i}" for i in range(400)], plan)
        self.assertAlmostEqual(sum(shares.values()), 1.0, places=5)
        self.assertGreater(shares["control"], 0.35)
        self.assertGreater(shares["treat"], 0.35)


if __name__ == "__main__":
    unittest.main()
