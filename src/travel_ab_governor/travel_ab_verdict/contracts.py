"""Contracts for deterministic traffic split verdicts and WAL audit entries."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class TrafficSplitVerdict:
    """Deterministic zero-contamination split verdict issued for a travel booking request."""

    verdict_id: str
    request_id: str
    corp_user_id: str
    active_domain_id: str
    plan_digest: str
    cache_hit: bool
    pre_stratum_tag: str
    fenced_post_events: int
    assignments: tuple[dict[str, Any], ...]
    reverted_layers: tuple[str, ...]
    journal_seq: int


@dataclass(frozen=True)
class GovernanceCycleSummary:
    """Summary of one governance evaluation cycle (SRM + refund watch + breaker)."""

    epoch_id: str
    layer_id: str
    srm_status: str
    srm_p_value: float
    refund_severity: str
    reverted: bool
    revert_ticket: dict[str, Any] | None
    srm_stock_status: str = ""
    stock_p_value: float = 1.0
    new_split_breached: bool = False
    stock_breached: bool = False


@dataclass(frozen=True)
class VerdictLedgerRow:
    """Deserialized historical verdict record from AbEpochStore."""

    verdict_id: str
    request_id: str
    corp_user_id: str
    plan_digest: str
    assignments: list[dict[str, Any]]
    reverted_layers: list[str]
    journal_seq: int
