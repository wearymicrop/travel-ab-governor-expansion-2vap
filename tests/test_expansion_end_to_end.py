"""End-to-end coverage for sticky expansion, migration audit endpoint, and split guardrail."""

from __future__ import annotations

import contextlib
import io
import json
import tempfile
import threading
import unittest
import urllib.request
from pathlib import Path

from travel_ab_governor.cli import main as governor_cli_main
from travel_ab_governor.server import start_governor_server


def _repo_base() -> Path:
    return Path(__file__).resolve().parents[1]


class TestExpansionEndToEnd(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = str(Path(self._tmp.name) / "exp_e2e.db")
        self.httpd, _ = start_governor_server("127.0.0.1", 0, db_path=self.db_path)
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(timeout=3.0)
        self._tmp.cleanup()

    def _call(self, method: str, path: str, body: dict | None = None) -> tuple[int, dict]:
        url = f"http://127.0.0.1:{self.port}{path}"
        raw = json.dumps(body).encode("utf-8") if body is not None else None
        headers = {"Content-Type": "application/json"} if raw is not None else {}
        req = urllib.request.Request(url, data=raw, headers=headers, method=method)
        with urllib.request.urlopen(req, timeout=5.0) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))

    def test_cli_expansion_retains_and_audits(self) -> None:
        cli_db = str(Path(self._tmp.name) / "cli_exp.db")
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = governor_cli_main(["--db-path", cli_db, "expansion", "--limit", "800"])
        self.assertEqual(rc, 0)
        out = json.loads(buf.getvalue())
        self.assertEqual(out["mode"], "expansion")
        self.assertTrue(out["expansion"]["pure_expansion"])
        self.assertGreater(out["retained_sticky_count"], 0)
        layer = "flight_recall_expand_layer"
        sticky = [
            a
            for v in out["verdicts"]
            for a in v["assignments"]
            if a["layer_id"] == layer and a["retention_kind"] == "PURE_EXPANSION_STICKY"
        ]
        self.assertGreater(len(sticky), 0)
        for a in sticky:
            self.assertEqual(a["retained_from_epoch_id"], "ep-recall-expand-v1")
        self.assertGreater(len(out["migrations"]), 0)

    def test_cli_migrations_reads_back_full_ledger(self) -> None:
        cli_db = str(Path(self._tmp.name) / "cli_mig.db")
        with contextlib.redirect_stdout(io.StringIO()):
            governor_cli_main(["--db-path", cli_db, "expansion", "--limit", "600"])
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = governor_cli_main(
                ["--db-path", cli_db, "migrations", "--layer-id", "flight_recall_expand_layer", "--limit", "500"]
            )
        self.assertEqual(rc, 0)
        out = json.loads(buf.getvalue())
        self.assertEqual(out["mode"], "migrations")
        self.assertGreater(out["count"], 0)
        kinds = {m["migration_kind"] for m in out["migrations"]}
        self.assertIn("PURE_EXPANSION_STICKY", kinds)

    def test_http_migrations_endpoint(self) -> None:
        st, body = self._call("GET", "/api/migrations")
        self.assertEqual(st, 200)
        self.assertIn("migrations", body)

    def test_http_guardrail_split_cohorts_do_not_false_stop(self) -> None:
        """存量偏斜由留桶造成时，护栏把存量与新增分开看，不触发停机。"""
        import json as _json

        expand = _json.loads(
            (_repo_base() / "sample_data" / "expansion_epochs.json").read_text(encoding="utf-8")
        )
        for ep in expand["epochs"]:
            st, _ = self._call("POST", "/api/epochs/register", ep)
            self.assertIn(st, (201, 200))
        _, eps = self._call("GET", "/api/epochs?layer_id=flight_recall_expand_layer")
        v2 = next(e for e in eps["epochs"] if e["epoch_id"] == "ep-recall-expand-v2")
        st_adv, _ = self._call(
            "POST", "/api/epochs/advance", {"epoch_id": "ep-recall-expand-v2", "expected_lock": v2["lock_version"]}
        )
        self.assertEqual(st_adv, 200)

        # successor plan: control .50 / semantic_bundle_v1 .30 / direct_fare_boost .20
        # stock is judged against predecessor v1 mix .40/.20/.40; new split against v2 mix.
        st, body = self._call(
            "POST",
            "/api/guardrail/evaluate",
            {
                "epoch_id": "ep-recall-expand-v2",
                "srm_observed_counts": {"control": 2200, "semantic_bundle_v1": 1200, "direct_fare_boost": 1000},
                "stock_exposure_counts": {"control": 1200, "semantic_bundle_v1": 600, "direct_fare_boost": 1200},
                "new_split_counts": {"control": 1000, "semantic_bundle_v1": 600, "direct_fare_boost": 400},
                "arm_refund_telemetry": {
                    "control": {"bookings": 200, "refunds": 10},
                    "semantic_bundle_v1": {"bookings": 200, "refunds": 11},
                    "direct_fare_boost": {"bookings": 200, "refunds": 10},
                },
            },
        )
        self.assertEqual(st, 200)
        summary = body["summary"]
        self.assertFalse(summary["reverted"])
        self.assertFalse(summary["new_split_breached"])
        self.assertTrue(summary["srm_stock_status"])


if __name__ == "__main__":
    unittest.main()
