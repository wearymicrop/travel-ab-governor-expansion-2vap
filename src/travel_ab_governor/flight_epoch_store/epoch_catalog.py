"""Epoch digest computation, UTC half-open interval checks, and row serialization."""

from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone
from typing import Any, Sequence

from travel_ab_governor.trip_hash_assigner.contracts import ArmWeightSpec

from .contracts import ALLOWED_EPOCH_STATUSES, EpochOverlapDiagnostic, LayerEpochRecord


def parse_utc_iso(raw_ts: str) -> datetime:
    """Parse ISO-8601 string into timezone-aware UTC datetime."""
    cleaned = raw_ts.strip()
    if cleaned.endswith("Z"):
        cleaned = cleaned[:-1] + "+00:00"
    dt = datetime.fromisoformat(cleaned)
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def compute_epoch_digest(
    *,
    epoch_id: str,
    layer_id: str,
    domain_id: str,
    layer_salt: str,
    arms: Sequence[ArmWeightSpec],
) -> str:
    """Compute SHA-256 fingerprint of an experiment epoch's routing definition."""
    payload = {
        "epoch_id": epoch_id,
        "layer_id": layer_id,
        "domain_id": domain_id,
        "layer_salt": layer_salt,
        "arms": [{"arm_id": a.arm_id, "weight": a.weight, "is_control": a.is_control} for a in arms],
    }
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def find_layer_window_overlaps(epochs: Sequence[LayerEpochRecord]) -> list[EpochOverlapDiagnostic]:
    """Check half-open [effective_from, effective_to) UTC overlaps among non-retired epochs."""
    grouped: dict[str, list[LayerEpochRecord]] = {}
    for ep in epochs:
        if ep.status in {"RETIRED", "REVERTED"}:
            continue
        start = parse_utc_iso(ep.effective_from)
        end = parse_utc_iso(ep.effective_to)
        if start >= end:
            raise ValueError(f"INVALID_EPOCH_WINDOW: {ep.epoch_id} start >= end")
        grouped.setdefault(ep.layer_id, []).append(ep)

    hits: list[EpochOverlapDiagnostic] = []
    for layer_id, group in sorted(grouped.items()):
        ordered = sorted(group, key=lambda e: (parse_utc_iso(e.effective_from), e.epoch_id))
        for i in range(len(ordered)):
            a = ordered[i]
            a0, a1 = parse_utc_iso(a.effective_from), parse_utc_iso(a.effective_to)
            for j in range(i + 1, len(ordered)):
                b = ordered[j]
                b0, b1 = parse_utc_iso(b.effective_from), parse_utc_iso(b.effective_to)
                lo = max(a0, b0)
                hi = min(a1, b1)
                if lo < hi:
                    hits.append(
                        EpochOverlapDiagnostic(
                            layer_id=layer_id,
                            epoch_a=a.epoch_id,
                            epoch_b=b.epoch_id,
                            overlap_from=lo.strftime("%Y-%m-%dT%H:%M:%SZ"),
                            overlap_to=hi.strftime("%Y-%m-%dT%H:%M:%SZ"),
                        )
                    )
    return hits


def deserialize_epoch(row: dict[str, Any]) -> LayerEpochRecord:
    """Convert an ab_layer_epochs SQLite row into LayerEpochRecord."""
    status = str(row["status"])
    if status not in ALLOWED_EPOCH_STATUSES:
        raise ValueError(f"UNKNOWN_EPOCH_STATUS: {status}")
    arm_items = json.loads(str(row["arms_json"]))
    arms = tuple(
        ArmWeightSpec(
            arm_id=str(item["arm_id"]),
            weight=float(item["weight"]),
            is_control=bool(item.get("is_control", False)),
        )
        for item in arm_items
    )
    return LayerEpochRecord(
        epoch_id=str(row["epoch_id"]),
        layer_id=str(row["layer_id"]),
        domain_id=str(row["domain_id"]),
        layer_salt=str(row["layer_salt"]),
        status=status,
        effective_from=str(row["effective_from"]),
        effective_to=str(row["effective_to"]),
        arms=arms,
        epoch_digest=str(row["epoch_digest"]),
        lock_version=int(row["lock_version"]),
        revert_reason=str(row.get("revert_reason", "")),
    )
