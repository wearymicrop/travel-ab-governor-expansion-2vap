"""Command-line runner for travel_ab_governor experiment splitting and circuit breaker."""

from __future__ import annotations

import argparse
import dataclasses
import json
import os
import tempfile
from pathlib import Path
from typing import Any, Callable

from travel_ab_governor.core import StaleEpochVersionError
from travel_ab_governor.travel_ab_verdict import TravelAbVerdictService


def _repo_base() -> Path:
    return Path(__file__).resolve().parents[2]


def resolve_governor_config(cfg_path: str | Path | None = None) -> dict[str, Any]:
    """Load governor policy JSON from explicit path, env var, or bundled config."""
    raw_loc = cfg_path or os.environ.get("TRAVEL_AB_POLICY_PATH") or (_repo_base() / "configs" / "governor_policy.json")
    path = Path(raw_loc)
    if not path.is_absolute():
        path = _repo_base() / path
    return json.loads(path.read_text(encoding="utf-8"))


def read_fixture_json(filename: str) -> dict[str, Any]:
    """Read a bundled sample_data JSON file."""
    return json.loads((_repo_base() / "sample_data" / filename).read_text(encoding="utf-8"))


def open_governor(db_file: str | None = None, cfg_path: str | None = None) -> TravelAbVerdictService:
    """Create a TravelAbVerdictService seeded with default layer epochs."""
    chosen_db = db_file or os.environ.get("TRAVEL_AB_DB_PATH")
    if not chosen_db:
        chosen_db = str(Path(tempfile.gettempdir()) / "travel_ab_governor_cli.db")
    svc = TravelAbVerdictService(chosen_db, resolve_governor_config(cfg_path))
    epochs_doc = read_fixture_json("layer_epochs.json")
    svc.seed_epochs(epochs_doc["epochs"])
    return svc


def _exec_demo(svc: TravelAbVerdictService, _args: argparse.Namespace) -> dict[str, Any]:
    req_doc = read_fixture_json("booking_requests.json")
    verdicts = [dataclasses.asdict(v) for v in svc.split_batch(req_doc["requests"])]
    repeat = [dataclasses.asdict(v) for v in svc.split_batch(req_doc["requests"])]
    staged = svc.epochs.get_epoch("ep-recall-v2")
    advance_info = None
    if staged and staged.status == "STAGED":
        receipt = svc.advance_layer_epoch("ep-recall-v2", staged.lock_version)
        advance_info = dataclasses.asdict(receipt)
    post_advance = [dataclasses.asdict(v) for v in svc.split_batch(req_doc["requests"])]
    return {
        "mode": "demo",
        "initial_verdicts": verdicts,
        "repeat_cache_hits": sum(1 for item in repeat if item["cache_hit"]),
        "epoch_advance": advance_info,
        "post_advance_verdicts": post_advance,
    }


def _exec_degraded(svc: TravelAbVerdictService, _args: argparse.Namespace) -> dict[str, Any]:
    deg_doc = read_fixture_json("degraded_arms.json")
    req_doc = read_fixture_json("booking_requests.json")
    cycle = svc.run_guardrail_cycle(
        epoch_id=deg_doc["epoch_id"],
        srm_observed_counts=deg_doc["srm_observed_counts"],
        arm_refund_telemetry=deg_doc["arm_refund_telemetry"],
    )
    post_revert = [dataclasses.asdict(v) for v in svc.split_batch(req_doc["requests"][:2])]

    overlap_msg = ""
    try:
        svc.epochs.register_epoch(
            epoch_id="ep-overlap-probe",
            layer_id="hotel_bundle_layer",
            domain_id="core_booking_domain",
            layer_salt="salt-overlap",
            status="STAGED",
            effective_from="2026-12-10T00:00:00Z",
            effective_to="2026-12-25T00:00:00Z",
            arms=[{"arm_id": "control", "weight": 0.5, "is_control": True}, {"arm_id": "t1", "weight": 0.5}],
        )
    except ValueError as err:
        overlap_msg = str(err)

    stale_msg = ""
    try:
        svc.advance_layer_epoch("ep-recall-v2", expected_lock=777)
    except StaleEpochVersionError as err:
        stale_msg = str(err)

    return {
        "mode": "degraded",
        "guardrail_cycle": dataclasses.asdict(cycle),
        "post_revert_verdicts": post_revert,
        "overlap_rejection": overlap_msg,
        "stale_lock_rejection": stale_msg,
    }


def _exec_split(svc: TravelAbVerdictService, args: argparse.Namespace) -> dict[str, Any]:
    verdict = svc.split_request(
        {
            "request_id": args.request_id,
            "corp_user_id": args.corp_user_id,
            "route_pair": args.route_pair,
            "cabin_tier": "economy",
            "request_ts": "2026-12-05T10:00:00Z",
            "covariate_events": [],
        }
    )
    return {"mode": "split", "verdict": dataclasses.asdict(verdict)}


def _exec_guardrail(svc: TravelAbVerdictService, _args: argparse.Namespace) -> dict[str, Any]:
    deg_doc = read_fixture_json("degraded_arms.json")
    cycle = svc.run_guardrail_cycle(
        epoch_id=deg_doc["epoch_id"],
        srm_observed_counts=deg_doc["srm_observed_counts"],
        arm_refund_telemetry=deg_doc["arm_refund_telemetry"],
    )
    return {"mode": "guardrail", "summary": dataclasses.asdict(cycle)}


def _exec_expansion(svc: TravelAbVerdictService, args: argparse.Namespace) -> dict[str, Any]:
    """Demonstrate pure-expansion stickiness: retain expanded-arm users, audit cross-arm moves."""
    req_doc = read_fixture_json("booking_requests.json")
    expand_doc = read_fixture_json("expansion_epochs.json")
    svc.seed_epochs(expand_doc["epochs"])
    staged = svc.epochs.get_epoch("ep-recall-expand-v2")
    advance_receipt = None
    if staged is not None and staged.status == "STAGED":
        advance_receipt = dataclasses.asdict(
            svc.advance_layer_epoch("ep-recall-expand-v2", staged.lock_version)
        )
    expansion = svc.grid.assess_expansion("ep-recall-expand-v1", "ep-recall-expand-v2")
    requests = [
        {
            "request_id": f"REQ-EXP-{i:03d}",
            "corp_user_id": f"CORP-EXP-{i:04d}",
            "route_pair": "SHA-PEK",
            "cabin_tier": "economy_flex",
            "request_ts": "2026-12-16T09:00:00Z",
            "covariate_events": [],
        }
        for i in range(int(args.limit))
    ]
    verdicts = [dataclasses.asdict(v) for v in svc.split_batch(requests)]
    layer = "flight_recall_expand_layer"
    retained = sum(
        1
        for v in verdicts
        for a in v["assignments"]
        if a["layer_id"] == layer and a["retention_kind"] == "PURE_EXPANSION_STICKY"
    )
    return {
        "mode": "expansion",
        "epoch_advance": advance_receipt,
        "expansion": dataclasses.asdict(expansion),
        "probe_user_count": len(requests),
        "retained_sticky_count": retained,
        "verdicts": verdicts,
        "migrations": [
            dataclasses.asdict(m) for m in svc.fetch_migrations(layer_id=layer, limit=20)
        ],
    }


def _exec_migrations(svc: TravelAbVerdictService, args: argparse.Namespace) -> dict[str, Any]:
    rows = [
        dataclasses.asdict(m)
        for m in svc.fetch_migrations(
            layer_id=args.layer_id,
            corp_user_id=args.corp_user_id,
            limit=args.limit,
        )
    ]
    return {"mode": "migrations", "count": len(rows), "migrations": rows}


DISPATCH_TABLE: dict[str, Callable[[TravelAbVerdictService, argparse.Namespace], dict[str, Any]]] = {
    "demo": _exec_demo,
    "degraded": _exec_degraded,
    "split": _exec_split,
    "guardrail": _exec_guardrail,
    "expansion": _exec_expansion,
    "migrations": _exec_migrations,
}


def make_cli_parser() -> argparse.ArgumentParser:
    """Build argument parser with demo, degraded, split, guardrail, expansion, migrations commands."""
    parser = argparse.ArgumentParser(prog="travel-ab-governor")
    parser.add_argument("--db-path", default=None)
    parser.add_argument("--policy-path", default=None)
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("demo")
    sub.add_parser("degraded")
    sp = sub.add_parser("split")
    sp.add_argument("--request-id", default="REQ-CLI-01")
    sp.add_argument("--corp-user-id", required=True)
    sp.add_argument("--route-pair", default="SHA-PEK")
    sub.add_parser("guardrail")
    ep = sub.add_parser("expansion")
    ep.add_argument("--limit", type=int, default=200)
    mp = sub.add_parser("migrations")
    mp.add_argument("--layer-id", default=None)
    mp.add_argument("--corp-user-id", default=None)
    mp.add_argument("--limit", type=int, default=200)
    return parser


def main(argv: list[str] | None = None) -> int:
    """Execute CLI command and emit JSON."""
    args = make_cli_parser().parse_args(argv)
    svc = open_governor(db_file=args.db_path, cfg_path=args.policy_path)
    output = DISPATCH_TABLE[args.cmd](svc, args)
    print(json.dumps(output, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
