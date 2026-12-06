"""End-to-end CLI and ThreadingHTTPServer tests for travel_ab_governor."""

from __future__ import annotations

import contextlib
import io
import json
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path

from travel_ab_governor.cli import main as governor_cli_main
from travel_ab_governor.server import start_governor_server


def _repo_base() -> Path:
    return Path(__file__).resolve().parents[1]


class TestEndToEndGovernor(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = str(Path(self._tmp.name) / "e2e_governor.db")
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
        try:
            with urllib.request.urlopen(req, timeout=5.0) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as err:
            return err.code, json.loads(err.read().decode("utf-8"))

    def test_http_healthz_and_routes(self) -> None:
        st_h, health = self._call("GET", "/healthz")
        self.assertEqual(st_h, 200)
        self.assertEqual(health["status"], "ok")
        self.assertEqual(health["active_epoch_count"], 2)

        st_r, routes = self._call("GET", "/routes")
        self.assertEqual(st_r, 200)
        patterns = {r["pattern"] for r in routes["routes"]}
        self.assertIn("^/api/split$", patterns)
        self.assertIn("^/api/guardrail/evaluate$", patterns)

    def test_http_split_advance_and_verdicts_ledger(self) -> None:
        reqs = json.loads((_repo_base() / "sample_data" / "booking_requests.json").read_text(encoding="utf-8"))
        st1, out1 = self._call("POST", "/api/split", reqs)
        self.assertEqual(st1, 200)
        self.assertEqual(out1["count"], 4)

        st_ep, eps = self._call("GET", "/api/epochs")
        self.assertEqual(st_ep, 200)
        v2 = next(e for e in eps["epochs"] if e["epoch_id"] == "ep-recall-v2")

        st_adv, adv = self._call(
            "POST",
            "/api/epochs/advance",
            {"epoch_id": "ep-recall-v2", "expected_lock": v2["lock_version"]},
        )
        self.assertEqual(st_adv, 200)
        self.assertEqual(adv["receipt"]["new_status"], "ACTIVE")

        st_v, vlist = self._call("GET", "/api/verdicts?limit=10")
        self.assertEqual(st_v, 200)
        self.assertGreaterEqual(vlist["count"], 4)

    def test_http_guardrail_breach_triggers_revert_and_fallback(self) -> None:
        deg = json.loads((_repo_base() / "sample_data" / "degraded_arms.json").read_text(encoding="utf-8"))
        st_g, gres = self._call("POST", "/api/guardrail/evaluate", deg)
        self.assertEqual(st_g, 200)
        self.assertTrue(gres["summary"]["reverted"])
        self.assertEqual(gres["summary"]["refund_severity"], "BREACH")

        reqs = json.loads((_repo_base() / "sample_data" / "booking_requests.json").read_text(encoding="utf-8"))
        st_s, vres = self._call("POST", "/api/split", reqs["requests"][0])
        self.assertEqual(st_s, 200)
        self.assertIn("flight_recall_layer", vres["verdict"]["reverted_layers"])

    def test_http_stale_epoch_lock_returns_409(self) -> None:
        st, body = self._call(
            "POST",
            "/api/epochs/advance",
            {"epoch_id": "ep-recall-v2", "expected_lock": 999},
        )
        self.assertEqual(st, 409)
        self.assertEqual(body["code"], "STALE_EPOCH_LOCK")

    def test_http_overlapping_epoch_registration_returns_400(self) -> None:
        st, body = self._call(
            "POST",
            "/api/epochs/register",
            {
                "epoch_id": "ep-bad-overlap",
                "layer_id": "hotel_bundle_layer",
                "layer_salt": "salt-bad",
                "status": "STAGED",
                "effective_from": "2026-12-10T00:00:00Z",
                "effective_to": "2026-12-25T00:00:00Z",
                "arms": [{"arm_id": "control", "weight": 0.5, "is_control": True}, {"arm_id": "t", "weight": 0.5}],
            },
        )
        self.assertEqual(st, 400)
        self.assertIn("EPOCH_WINDOW_OVERLAP", body["error"])

    def test_cli_demo_degraded_split_and_guardrail_subcommands(self) -> None:
        cli_db = str(Path(self._tmp.name) / "cli_gov.db")
        for args_list, expected_mode in (
            (["--db-path", cli_db, "demo"], "demo"),
            (["--db-path", cli_db, "split", "--corp-user-id", "CORP-Z-9"], "split"),
            (["--db-path", cli_db, "guardrail"], "guardrail"),
            (["--db-path", cli_db, "degraded"], "degraded"),
        ):
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = governor_cli_main(args_list)
            self.assertEqual(rc, 0)
            parsed = json.loads(buf.getvalue())
            self.assertEqual(parsed["mode"], expected_mode)


if __name__ == "__main__":
    unittest.main()
