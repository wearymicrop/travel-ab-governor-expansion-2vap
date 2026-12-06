"""Unit tests for ratio_srm_checker subpackage."""

from __future__ import annotations

import math
import unittest
from decimal import Decimal

from travel_ab_governor.ratio_srm_checker import RatioSrmCheckerService
from travel_ab_governor.trip_hash_assigner import ArmWeightSpec, TripHashAssignerService


class TestRatioSrmChecker(unittest.TestCase):
    def setUp(self) -> None:
        self.hasher = TripHashAssignerService(total_slots=10000)
        self.srm = RatioSrmCheckerService(p_value_alpha=0.001, min_total_exposures=30, variance_eps=1e-9)
        self.plan = self.hasher.build_plan(
            "flight_recall_layer",
            "salt-1",
            (
                ArmWeightSpec("control", 0.5, is_control=True),
                ArmWeightSpec("treat_a", 0.25),
                ArmWeightSpec("treat_b", 0.25),
            ),
        )

    def test_balanced_traffic_passes_srm_chi2_check(self) -> None:
        report = self.srm.check_srm(
            epoch_id="ep-1",
            plan=self.plan,
            observed_counts={"control": 502, "treat_a": 248, "treat_b": 250},
        )
        self.assertFalse(report.srm_breached)
        self.assertEqual(report.status_code, "SRM_PASS")
        self.assertGreater(report.p_value, 0.5)

    def test_skewed_traffic_triggers_srm_breach(self) -> None:
        report = self.srm.check_srm(
            epoch_id="ep-1",
            plan=self.plan,
            observed_counts={"control": 700, "treat_a": 100, "treat_b": 200},
        )
        self.assertTrue(report.srm_breached)
        self.assertEqual(report.status_code, "SRM_BREACH")
        self.assertLess(report.p_value, 0.001)
        self.assertIn("SRM_RATIO_MISMATCH_BREACH", report.reason_codes)

    def test_empty_exposure_window_and_zero_arm_safe(self) -> None:
        """Zero total exposures and zero-exposure arm return safe diagnostics without 0/0 crash."""
        empty_rep = self.srm.check_srm(
            epoch_id="ep-empty",
            plan=self.plan,
            observed_counts={"control": 0, "treat_a": 0, "treat_b": 0},
        )
        self.assertEqual(empty_rep.status_code, "EMPTY_EXPOSURE_WINDOW")
        self.assertFalse(empty_rep.srm_breached)

        zero_arm_rep = self.srm.check_srm(
            epoch_id="ep-zero-arm",
            plan=self.plan,
            observed_counts={"control": 80, "treat_a": 0, "treat_b": 40},
        )
        self.assertTrue(zero_arm_rep.srm_breached)
        self.assertIn("ZERO_EXPOSURE_ARM", zero_arm_rep.reason_codes)

    def test_welford_large_offset_gmv_avoids_cancellation(self) -> None:
        """Welford metric tracker handles 1e5 + small delta without negative variance."""
        obs = [100520.0, 100521.0, 100519.0, 100520.5, 100519.5]
        summary = self.srm.summarize_arm_metric("control", obs)
        self.assertEqual(summary.sample_count, 5)
        self.assertAlmostEqual(summary.mean, 100520.0, places=6)
        self.assertAlmostEqual(summary.variance, 0.5, places=6)
        self.assertFalse(math.isnan(summary.std))

    def test_welford_constant_arm_zero_variance_guarded(self) -> None:
        """Constant order amounts guard zero variance with eps inside sqrt."""
        summary = self.srm.summarize_arm_metric("treat_a", [100400.0, 100400.0, 100400.0])
        self.assertTrue(summary.zero_variance_guarded)
        self.assertEqual(summary.variance, 0.0)
        self.assertGreater(summary.std, 0.0)

    def test_extreme_logits_logsumexp_and_softmax_precision(self) -> None:
        """LogSumExp and Softmax handle +-500 logits without overflow or NaN."""
        logits = [500.0, 499.0, -500.0]
        res = self.srm.compute_arm_posterior_weights(logits)
        probs = res["probabilities"]
        assert isinstance(probs, tuple)
        self.assertAlmostEqual(sum(probs), 1.0, places=9)
        self.assertFalse(any(math.isnan(p) or math.isinf(p) for p in probs))

        # Verify against high-precision Decimal reference
        dec_exps = [Decimal(x).exp() for x in (0.0, -1.0, -1000.0)]
        ref_lse = float(Decimal(500) + sum(dec_exps).ln())
        self.assertLess(abs(float(res["logsumexp"]) - ref_lse), 1e-6)


if __name__ == "__main__":
    unittest.main()
