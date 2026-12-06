"""Regression tests for stock-vs-new SRM separation under sticky expansion."""

from __future__ import annotations

import unittest

from travel_ab_governor.ratio_srm_checker import RatioSrmCheckerService
from travel_ab_governor.trip_hash_assigner import ArmWeightSpec, TripHashAssignerService


class TestSplitSrmGuardrail(unittest.TestCase):
    def setUp(self) -> None:
        self.hasher = TripHashAssignerService(total_slots=10000)
        self.srm = RatioSrmCheckerService(p_value_alpha=0.001, min_total_exposures=30)
        self.pre = self.hasher.build_plan(
            "L", "s",
            (ArmWeightSpec("control", .4, True), ArmWeightSpec("A", .2), ArmWeightSpec("B", .4)),
        )
        self.succ = self.hasher.build_plan(
            "L", "s",
            (ArmWeightSpec("control", .6, True), ArmWeightSpec("A", .3), ArmWeightSpec("B", .1)),
        )
        self.pred_weights = {r.arm_id: float(r.slot_count) for r in self.pre.ranges}

    def test_legitimate_stock_skew_does_not_trigger_imbalance_stop(self) -> None:
        """合理留桶改变存量曝光占比，但不得触发失衡误停。"""
        stock = {"control": 1600, "A": 800, "B": 1600}   # retained under predecessor mix
        new = {"control": 240, "A": 120, "B": 40}        # incremental traffic under successor mix
        total = {k: stock[k] + new[k] for k in stock}
        report = self.srm.check_srm(
            epoch_id="ep-x", plan=self.succ, observed_counts=total,
            stock_counts=stock, new_counts=new, predecessor_weights=self.pred_weights,
        )
        self.assertTrue(report.cohort_separation_enabled)
        self.assertFalse(report.srm_breached)
        self.assertFalse(report.stock_breached)
        self.assertFalse(report.new_split_breached)
        self.assertEqual(report.status_code, "SRM_PASS")

    def test_naive_absolute_mix_would_false_alarm_on_same_data(self) -> None:
        """对照：若不分桶而直接按新配额看绝对值，会误报 SRM。"""
        stock = {"control": 1600, "A": 800, "B": 1600}
        new = {"control": 240, "A": 120, "B": 40}
        total = {k: stock[k] + new[k] for k in stock}
        naive = self.srm.check_srm(epoch_id="ep-x", plan=self.succ, observed_counts=total)
        self.assertTrue(naive.srm_breached)
        self.assertLess(naive.p_value, 0.001)

    def test_genuine_new_split_drift_still_breaches(self) -> None:
        """新增分流真实偏斜仍必须熔断。"""
        stock = {"control": 1600, "A": 800, "B": 1600}
        bad_new = {"control": 120, "A": 60, "B": 220}
        total = {k: stock[k] + bad_new[k] for k in stock}
        report = self.srm.check_srm(
            epoch_id="ep-x", plan=self.succ, observed_counts=total,
            stock_counts=stock, new_counts=bad_new, predecessor_weights=self.pred_weights,
        )
        self.assertTrue(report.srm_breached)
        self.assertTrue(report.new_split_breached)
        self.assertIn("NEW_SPLIT_IMBALANCE", report.reason_codes)
        self.assertIn("SRM_RATIO_MISMATCH_BREACH", report.reason_codes)

    def test_stock_imbalance_reported_but_does_not_stop_when_new_split_healthy(self) -> None:
        """存量自身异常单独标记，但不单独触发新分流停机。"""
        stock = {"control": 2400, "A": 400, "B": 1200}   # skew within stock
        new = {"control": 240, "A": 120, "B": 40}
        total = {k: stock[k] + new[k] for k in stock}
        report = self.srm.check_srm(
            epoch_id="ep-x", plan=self.succ, observed_counts=total,
            stock_counts=stock, new_counts=new, predecessor_weights=self.pred_weights,
        )
        self.assertTrue(report.stock_breached)
        self.assertFalse(report.new_split_breached)
        self.assertFalse(report.srm_breached)
        self.assertEqual(report.status_code, "SRM_STOCK_SKEW")
        self.assertIn("STOCK_EXPOSURE_IMBALANCE", report.reason_codes)


if __name__ == "__main__":
    unittest.main()
