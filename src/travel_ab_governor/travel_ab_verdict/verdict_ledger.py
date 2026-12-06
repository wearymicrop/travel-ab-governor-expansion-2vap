"""Verdict persistence, serialization, and WAL ledger deserialization helpers."""

from __future__ import annotations

import hashlib
import json
from typing import Any, Sequence

from travel_ab_governor.core import AbEpochStore
from travel_ab_governor.layer_ortho_grid.contracts import OrthoGridSnapshot

from .contracts import TrafficSplitVerdict, VerdictLedgerRow


def build_verdict_id(request_id: str, plan_digest: str) -> str:
    """Generate deterministic verdict ID from request_id and plan_digest."""
    digest = hashlib.sha256(f"{request_id}|{plan_digest}".encode("utf-8")).hexdigest()[:14]
    return f"VRD-{digest}"


def commit_split_verdict(store: AbEpochStore, snapshot: OrthoGridSnapshot) -> TrafficSplitVerdict:
    """Persist an OrthoGridSnapshot as an immutable TrafficSplitVerdict in AbEpochStore."""
    verdict_id = build_verdict_id(snapshot.request_id, snapshot.plan_digest)
    assignments = [
        {
            "layer_id": d.layer_id,
            "epoch_id": d.epoch_id,
            "domain_id": d.domain_id,
            "arm_id": d.arm_id,
            "slot": d.slot,
            "is_control": d.is_control,
            "reverted_fallback": d.reverted_fallback,
            "retained_from_epoch_id": d.retained_from_epoch_id,
            "retention_kind": d.retention_kind,
            "fallback_cause": d.fallback_cause,
        }
        for d in snapshot.decisions
    ]
    reverted_layers = sorted({d.layer_id for d in snapshot.decisions if d.reverted_fallback})
    seq = store.write_verdict(
        verdict_id=verdict_id,
        request_id=snapshot.request_id,
        corp_user_id=snapshot.corp_user_id,
        plan_digest=snapshot.plan_digest,
        assignments=assignments,
        reverted_layers=reverted_layers,
    )
    return TrafficSplitVerdict(
        verdict_id=verdict_id,
        request_id=snapshot.request_id,
        corp_user_id=snapshot.corp_user_id,
        active_domain_id=snapshot.active_domain_id,
        plan_digest=snapshot.plan_digest,
        cache_hit=snapshot.cache_hit,
        pre_stratum_tag=snapshot.covariate.stratum_tag,
        fenced_post_events=snapshot.covariate.fenced_post_events,
        assignments=tuple(assignments),
        reverted_layers=tuple(reverted_layers),
        journal_seq=seq,
    )


def parse_verdict_rows(rows: Sequence[dict[str, Any]]) -> list[VerdictLedgerRow]:
    """Decode raw SQLite ab_verdict_log rows into typed VerdictLedgerRow objects."""
    out: list[VerdictLedgerRow] = []
    for row in rows:
        out.append(
            VerdictLedgerRow(
                verdict_id=str(row["verdict_id"]),
                request_id=str(row["request_id"]),
                corp_user_id=str(row["corp_user_id"]),
                plan_digest=str(row["plan_digest"]),
                assignments=json.loads(str(row["assignments_json"])),
                reverted_layers=json.loads(str(row["reverted_layers_json"])),
                journal_seq=int(row["journal_seq"]),
            )
        )
    return out
