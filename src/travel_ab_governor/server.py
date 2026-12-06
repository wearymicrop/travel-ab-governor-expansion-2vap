"""Standard-library ThreadingHTTPServer JSON API for travel_ab_governor."""

from __future__ import annotations

import argparse
import dataclasses
import json
import os
import re
import tempfile
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

from travel_ab_governor.cli import read_fixture_json, resolve_governor_config
from travel_ab_governor.core import StaleEpochVersionError
from travel_ab_governor.travel_ab_verdict import TravelAbVerdictService


class GovernorRouter:
    """Dispatches HTTP requests to travel_ab_governor domain services."""

    ENDPOINTS: tuple[tuple[str, str, str], ...] = (
        ("GET", r"^/healthz$", "_get_healthz"),
        ("GET", r"^/routes$", "_get_routes"),
        ("GET", r"^/api/epochs$", "_get_epochs"),
        ("POST", r"^/api/epochs/register$", "_post_register_epoch"),
        ("POST", r"^/api/epochs/advance$", "_post_advance_epoch"),
        ("POST", r"^/api/split$", "_post_split"),
        ("POST", r"^/api/guardrail/evaluate$", "_post_guardrail"),
        ("GET", r"^/api/verdicts$", "_get_verdicts"),
        ("GET", r"^/api/migrations$", "_get_migrations"),
    )

    def __init__(self, governor: TravelAbVerdictService) -> None:
        self.governor = governor

    def dispatch(self, method: str, raw_url: str, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        parsed = urlparse(raw_url)
        query = parse_qs(parsed.query)
        for ep_method, regex, fn_name in self.ENDPOINTS:
            if ep_method == method and re.match(regex, parsed.path):
                return getattr(self, fn_name)(body, query)
        return HTTPStatus.NOT_FOUND, {"error": f"Unknown route {method} {parsed.path}"}

    def _get_healthz(self, _body: dict[str, Any], _query: dict[str, list[str]]) -> tuple[int, dict[str, Any]]:
        active = self.governor.epochs.get_active_epochs()
        return HTTPStatus.OK, {
            "status": "ok",
            "service": "travel_ab_governor",
            "active_epoch_count": len(active),
        }

    def _get_routes(self, _body: dict[str, Any], _query: dict[str, list[str]]) -> tuple[int, dict[str, Any]]:
        return HTTPStatus.OK, {
            "routes": [{"method": m, "pattern": p} for m, p, _ in self.ENDPOINTS]
        }

    def _get_epochs(self, _body: dict[str, Any], query: dict[str, list[str]]) -> tuple[int, dict[str, Any]]:
        layer_id = query.get("layer_id", [None])[0]
        epochs = [ep.to_dict() for ep in self.governor.epochs.list_epochs(layer_id)]
        overlaps = [dataclasses.asdict(o) for o in self.governor.epochs.audit_window_overlaps(layer_id)]
        return HTTPStatus.OK, {"epochs": epochs, "overlaps": overlaps}

    def _post_register_epoch(self, body: dict[str, Any], _query: dict[str, list[str]]) -> tuple[int, dict[str, Any]]:
        ep = self.governor.epochs.register_epoch(
            epoch_id=str(body["epoch_id"]),
            layer_id=str(body["layer_id"]),
            domain_id=str(body.get("domain_id", "core_booking_domain")),
            layer_salt=str(body["layer_salt"]),
            status=str(body.get("status", "DRAFT")),
            effective_from=str(body["effective_from"]),
            effective_to=str(body["effective_to"]),
            arms=body["arms"],
            expected_lock=body.get("expected_lock"),
        )
        return HTTPStatus.CREATED, {"epoch": ep.to_dict()}

    def _post_advance_epoch(self, body: dict[str, Any], _query: dict[str, list[str]]) -> tuple[int, dict[str, Any]]:
        receipt = self.governor.advance_layer_epoch(
            epoch_id=str(body["epoch_id"]),
            expected_lock=int(body["expected_lock"]),
        )
        return HTTPStatus.OK, {"receipt": dataclasses.asdict(receipt)}

    def _post_split(self, body: dict[str, Any], _query: dict[str, list[str]]) -> tuple[int, dict[str, Any]]:
        if "requests" in body:
            items = [dataclasses.asdict(v) for v in self.governor.split_batch(body["requests"])]
            return HTTPStatus.OK, {"count": len(items), "verdicts": items}
        verdict = self.governor.split_request(body)
        return HTTPStatus.OK, {"verdict": dataclasses.asdict(verdict)}

    def _post_guardrail(self, body: dict[str, Any], _query: dict[str, list[str]]) -> tuple[int, dict[str, Any]]:
        summary = self.governor.run_guardrail_cycle(
            epoch_id=str(body["epoch_id"]),
            srm_observed_counts=body.get("srm_observed_counts", {}),
            arm_refund_telemetry=body.get("arm_refund_telemetry", {}),
            stock_exposure_counts=body.get("stock_exposure_counts"),
            new_split_counts=body.get("new_split_counts"),
        )
        return HTTPStatus.OK, {"summary": dataclasses.asdict(summary)}

    def _get_migrations(self, _body: dict[str, Any], query: dict[str, list[str]]) -> tuple[int, dict[str, Any]]:
        rows = [
            dataclasses.asdict(r)
            for r in self.governor.fetch_migrations(
                layer_id=query.get("layer_id", [None])[0],
                corp_user_id=query.get("corp_user_id", [None])[0],
                limit=int(query.get("limit", ["200"])[0]),
            )
        ]
        return HTTPStatus.OK, {"count": len(rows), "migrations": rows}

    def _get_verdicts(self, _body: dict[str, Any], query: dict[str, list[str]]) -> tuple[int, dict[str, Any]]:
        limit = int(query.get("limit", ["50"])[0])
        rows = [dataclasses.asdict(r) for r in self.governor.fetch_verdicts(limit=limit)]
        return HTTPStatus.OK, {"count": len(rows), "verdicts": rows}


def _build_handler(router: GovernorRouter) -> type[BaseHTTPRequestHandler]:
    class GovernorHttpHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

        def _reply(self, code: int, doc: dict[str, Any]) -> None:
            encoded = json.dumps(doc, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(encoded)))
            self.end_headers()
            self.wfile.write(encoded)

        def _handle(self, method: str) -> None:
            payload: dict[str, Any] = {}
            if method == "POST":
                size = int(self.headers.get("Content-Length", "0") or 0)
                if size > 0:
                    payload = json.loads(self.rfile.read(size).decode("utf-8"))
            try:
                code, doc = router.dispatch(method, self.path, payload)
                self._reply(code, doc)
            except StaleEpochVersionError as exc:
                self._reply(HTTPStatus.CONFLICT, {"error": str(exc), "code": "STALE_EPOCH_LOCK"})
            except (ValueError, KeyError) as exc:
                self._reply(HTTPStatus.BAD_REQUEST, {"error": str(exc)})

        def do_GET(self) -> None:
            self._handle("GET")

        def do_POST(self) -> None:
            self._handle("POST")

    return GovernorHttpHandler


def start_governor_server(
    host: str = "127.0.0.1",
    port: int = 18416,
    *,
    db_path: str | None = None,
    seed_epochs: bool = True,
) -> tuple[ThreadingHTTPServer, GovernorRouter]:
    """Instantiate ThreadingHTTPServer bound to host:port."""
    resolved_db = db_path or os.environ.get("TRAVEL_AB_DB_PATH")
    if not resolved_db:
        resolved_db = str(Path(tempfile.gettempdir()) / "travel_ab_governor_srv.db")
    governor = TravelAbVerdictService(resolved_db, resolve_governor_config())
    if seed_epochs:
        governor.seed_epochs(read_fixture_json("layer_epochs.json")["epochs"])
    router = GovernorRouter(governor)
    httpd = ThreadingHTTPServer((host, port), _build_handler(router))
    return httpd, router


def main(argv: list[str] | None = None) -> int:
    """Run travel_ab_governor HTTP service."""
    parser = argparse.ArgumentParser(description="travel_ab_governor HTTP service")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=18416)
    parser.add_argument("--db-path", default=None)
    args = parser.parse_args(argv)
    httpd, _ = start_governor_server(args.host, args.port, db_path=args.db_path)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
