"""Pre-experiment covariate leakage fence, domain DAG cycle check, and digest-bound routing."""

from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone
from typing import Any, Mapping, Sequence

from travel_ab_governor.flight_epoch_store.contracts import LayerEpochRecord

from .contracts import ExpansionStickinessPlan, PreExperimentCovariate


def _parse_ts(ts: str) -> datetime:
    cleaned = ts.strip()
    if cleaned.endswith("Z"):
        cleaned = cleaned[:-1] + "+00:00"
    dt = datetime.fromisoformat(cleaned)
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def fence_pre_experiment_covariates(
    corp_user_id: str,
    covariate_events: Sequence[dict[str, Any]],
    layer_effective_from: str,
) -> PreExperimentCovariate:
    """Filter covariate history strictly to event_ts < layer_effective_from to block leakage."""
    cutoff_dt = _parse_ts(layer_effective_from)
    pre_orders: list[dict[str, Any]] = []
    fenced_count = 0

    for ev in covariate_events:
        ev_ts = str(ev.get("event_ts", "")).strip()
        if not ev_ts:
            fenced_count += 1
            continue
        if _parse_ts(ev_ts) < cutoff_dt:
            pre_orders.append(ev)
        else:
            fenced_count += 1

    count = len(pre_orders)
    if count == 0:
        return PreExperimentCovariate(
            corp_user_id=corp_user_id,
            cutoff_ts_utc=cutoff_dt.strftime("%Y-%m-%dT%H:%M:%SZ"),
            pre_order_count=0,
            pre_avg_amount_cny=0.0,
            pre_refund_rate=0.0,
            fenced_post_events=fenced_count,
            stratum_tag="cold_corp",
        )

    total_amt = sum(float(item.get("order_amount_cny", 0.0)) for item in pre_orders)
    refunds = sum(1 for item in pre_orders if bool(item.get("refunded", False)))
    avg_amt = total_amt / count
    refund_rate = refunds / count
    if avg_amt >= 2000.0:
        stratum = "high_yield_corp"
    elif refund_rate >= 0.25:
        stratum = "high_refund_risk_corp"
    else:
        stratum = "standard_corp"

    return PreExperimentCovariate(
        corp_user_id=corp_user_id,
        cutoff_ts_utc=cutoff_dt.strftime("%Y-%m-%dT%H:%M:%SZ"),
        pre_order_count=count,
        pre_avg_amount_cny=round(avg_amt, 4),
        pre_refund_rate=round(refund_rate, 6),
        fenced_post_events=fenced_count,
        stratum_tag=stratum,
    )


def validate_domain_dependency_dag(edges: Sequence[tuple[str, str]]) -> tuple[str, ...]:
    """Detect cycles in experiment domain / layer inheritance graph."""
    nodes: set[str] = set()
    outgoing: dict[str, set[str]] = {}
    indeg: dict[str, int] = {}
    for src, dst in edges:
        nodes.add(src)
        nodes.add(dst)
        outgoing.setdefault(src, set())
        indeg.setdefault(src, 0)
        indeg.setdefault(dst, 0)
        if dst not in outgoing[src]:
            outgoing[src].add(dst)
            indeg[dst] += 1

    ready = sorted(n for n, d in indeg.items() if d == 0)
    topo: list[str] = []
    while ready:
        cur = ready.pop(0)
        topo.append(cur)
        for nxt in sorted(outgoing.get(cur, ())):
            indeg[nxt] -= 1
            if indeg[nxt] == 0:
                ready.append(nxt)
                ready.sort()

    if len(topo) != len(nodes):
        stuck = sorted(n for n in nodes if n not in topo)
        raise ValueError(f"ORTHO_DOMAIN_DAG_CYCLE: nodes={','.join(stuck)}")
    return tuple(topo)


def compute_grid_plan_digest(
    *,
    code_version: str,
    epochs: Sequence[LayerEpochRecord],
    policy: dict[str, Any],
) -> str:
    """Compute SHA-256 fingerprint across code version, active/reverted epochs, and policy."""
    epoch_summary = [
        {
            "epoch_id": ep.epoch_id,
            "layer_id": ep.layer_id,
            "status": ep.status,
            "epoch_digest": ep.epoch_digest,
            "lock_version": ep.lock_version,
        }
        for ep in sorted(epochs, key=lambda e: (e.layer_id, e.epoch_id))
    ]
    blob = json.dumps(
        {
            "code_version": code_version,
            "epochs": epoch_summary,
            "policy": policy,
        },
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return hashlib.sha256(blob).hexdigest()


def select_mutually_exclusive_domain(corp_user_id: str, domains: Sequence[str]) -> str:
    """Deterministically assign corp_user_id to one mutually exclusive experiment domain."""
    ordered = sorted(set(domains))
    if not ordered:
        return "core_booking_domain"
    if len(ordered) == 1:
        return ordered[0]
    digest = hashlib.sha256(f"domain_mutex::{corp_user_id}".encode("utf-8")).digest()
    idx = int.from_bytes(digest[:4], "big") % len(ordered)
    return ordered[idx]


def windows_are_contiguous(predecessor: LayerEpochRecord, successor: LayerEpochRecord) -> bool:
    """Return True when successor starts exactly at predecessor's half-open window end."""
    try:
        return _parse_ts(predecessor.effective_to) == _parse_ts(successor.effective_from)
    except ValueError:
        return False


def assess_expansion_stickiness(
    *,
    predecessor: LayerEpochRecord,
    successor: LayerEpochRecord,
    predecessor_slots: Mapping[str, int],
    successor_slots: Mapping[str, int],
    code_version_changed: bool = False,
) -> ExpansionStickinessPlan:
    """Classify successor as a pure quota expansion that justifies retaining expanded-arm users."""
    predecessor_arms = {a.arm_id for a in predecessor.arms}
    successor_by_id = {a.arm_id: a for a in successor.arms}
    inherited = tuple(sorted(predecessor_arms & set(successor_by_id)))
    removed = tuple(sorted(predecessor_arms - set(successor_by_id)))
    expanded = tuple(
        arm_id
        for arm_id in inherited
        if successor_slots.get(arm_id, 0) > predecessor_slots.get(arm_id, 0)
    )
    added = tuple(sorted(set(successor_by_id) - predecessor_arms))
    window_contiguous = windows_are_contiguous(predecessor, successor)
    same_domain = predecessor.domain_id == successor.domain_id
    same_salt = predecessor.layer_salt == successor.layer_salt
    same_layer = predecessor.layer_id == successor.layer_id

    reasons: list[str] = []
    if not same_layer:
        reasons.append("LAYER_CHANGED")
    if not same_domain:
        reasons.append("DOMAIN_CHANGED")
    if not same_salt:
        reasons.append("LAYER_SALT_CHANGED")
    if not window_contiguous:
        reasons.append("EPOCH_WINDOW_NOT_CONTIGUOUS")
    if removed:
        reasons.append(f"ARMS_REMOVED:{','.join(removed)}")
    if code_version_changed:
        reasons.append("CODE_VERSION_CHANGED")
    if not expanded and not added:
        reasons.append("NO_ARM_EXPANDED")

    pure = not reasons
    return ExpansionStickinessPlan(
        layer_id=successor.layer_id,
        predecessor_epoch_id=predecessor.epoch_id,
        successor_epoch_id=successor.epoch_id,
        pure_expansion=pure,
        window_contiguous=window_contiguous,
        code_version_changed=code_version_changed,
        expanded_arms=expanded if pure else (),
        inherited_arms=inherited,
        successor_effective_from=successor.effective_from,
        successor_effective_to=successor.effective_to,
        reason="PURE_EXPANSION" if pure else ";".join(reasons),
    )


def build_migration_id(
    layer_id: str,
    corp_user_id: str,
    from_epoch_id: str,
    to_epoch_id: str,
    migration_kind: str,
) -> str:
    """Generate a deterministic append-only ID for one cross-arm migration record."""
    raw = f"{layer_id}|{corp_user_id}|{from_epoch_id}|{to_epoch_id}|{migration_kind}"
    return f"MIG-{hashlib.sha256(raw.encode('utf-8')).hexdigest()[:16]}"
