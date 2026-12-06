"""Unit tests for travel_ab_verdict subpackage."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from travel_ab_governor.travel_ab_verdict import TravelAbVerdictService


def _repo_base() -> Path:
    return Path(__file__).resolve().parents[1]


class TestTravelAbVerdict(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.policy = json.loads((_repo_base() / "configs" / "governor_policy.json").read_text(encoding="utf-8"))
        self.epochs_doc = json.loads((_repo_base() / "sample_data" / "layer_epochs.json").read_text(encoding="utf-8"))
        self.reqs_doc = json.loads((_repo_base() / "sample_data" / "booking_requests.json").read_text(encoding="utf-8"))
        self.deg_doc = json.loads((_repo_base() / "sample_data" / "degraded_arms.json").read_text(encoding="utf-8"))
        self.svc = TravelAbVerdictService(Path(self._tmp.name) / "verdicts.db", self.policy)
        self.svc.seed_epochs(self.epochs_doc["epochs"])

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_split_batch_persists_deterministic_verdicts(self) -> None:
        verdicts = self.svc.split_batch(self.reqs_doc["requests"])
        self.assertEqual(len(verdicts), 4)
        self.assertEqual(verdicts[0].fenced_post_events, 1)
        stored = self.svc.fetch_verdicts(limit=10)
        self.assertEqual(len(stored), 4)

    def test_hamilton_slot_sum_conserved_across_all_active_layers(self) -> None:
        """Every active epoch produces exact 10000-slot Hamilton plan."""
        for ep in self.svc.epochs.get_active_epochs():
            plan = self.svc.hasher.build_plan(ep.layer_id, ep.layer_salt, ep.arms)
            self.assertEqual(plan.slot_sum, 10000)

    def test_epoch_advance_invalidates_cache_and_updates_verdict_digest(self) -> None:
        """Advancing ep-recall-v2 invalidates v1 plan cache and updates plan_digest."""
        v1 = self.svc.split_request(self.reqs_doc["requests"][0])
        v1_repeat = self.svc.split_request(self.reqs_doc["requests"][0])
        self.assertTrue(v1_repeat.cache_hit)

        staged = self.svc.epochs.get_epoch("ep-recall-v2")
        assert staged is not None
        receipt = self.svc.advance_layer_epoch("ep-recall-v2", staged.lock_version)
        self.assertEqual(receipt.new_status, "ACTIVE")
        self.assertEqual(receipt.invalidated_plans, 1)

        v2 = self.svc.split_request(self.reqs_doc["requests"][0])
        self.assertFalse(v2.cache_hit)
        self.assertNotEqual(v1.plan_digest, v2.plan_digest)

    def test_guardrail_cycle_reverts_layer_and_verdicts_fallback_to_control(self) -> None:
        cycle = self.svc.run_guardrail_cycle(
            epoch_id=self.deg_doc["epoch_id"],
            srm_observed_counts=self.deg_doc["srm_observed_counts"],
            arm_refund_telemetry=self.deg_doc["arm_refund_telemetry"],
        )
        self.assertTrue(cycle.reverted)
        self.assertEqual(cycle.srm_status, "SRM_BREACH")
        self.assertEqual(cycle.refund_severity, "BREACH")

        verdict = self.svc.split_request(self.reqs_doc["requests"][0])
        self.assertIn("flight_recall_layer", verdict.reverted_layers)
        flight_hit = next(a for a in verdict.assignments if a["layer_id"] == "flight_recall_layer")
        self.assertTrue(flight_hit["is_control"])
        self.assertTrue(flight_hit["reverted_fallback"])

    def test_pre_experiment_covariate_fence_preserved_in_verdict(self) -> None:
        """Post-exposure events are fenced from pre_stratum_tag computation."""
        req = dict(self.reqs_doc["requests"][0])
        verdict = self.svc.split_request(req)
        self.assertEqual(verdict.fenced_post_events, 1)
        self.assertEqual(verdict.pre_stratum_tag, "standard_corp")

    def test_wal_journal_records_epoch_and_verdict_operations(self) -> None:
        self.svc.split_request(self.reqs_doc["requests"][0])
        entries = self.svc.store.read_journal(limit=20)
        kinds = {e["op_kind"] for e in entries}
        self.assertIn("EPOCH_SAVED", kinds)
        self.assertIn("VERDICT_ISSUED", kinds)


if __name__ == "__main__":
    unittest.main()
