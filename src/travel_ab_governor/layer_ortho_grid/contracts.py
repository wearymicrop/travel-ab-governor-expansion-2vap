"""Contracts for orthogonal layer routing and pre-experiment covariate fencing."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class BookingTrafficRequest:
    """Incoming corporate travel booking page recommendation request."""

    request_id: str
    corp_user_id: str
    route_pair: str
    cabin_tier: str
    request_ts: str
    covariate_events: tuple[dict[str, Any], ...] = field(default_factory=tuple)

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> BookingTrafficRequest:
        """Build request object from parsed JSON payload."""
        return cls(
            request_id=str(raw["request_id"]).strip(),
            corp_user_id=str(raw["corp_user_id"]).strip(),
            route_pair=str(raw.get("route_pair", "UNKNOWN")).strip().upper(),
            cabin_tier=str(raw.get("cabin_tier", "economy")).strip().lower(),
            request_ts=str(raw.get("request_ts", "1970-01-01T00:00:00Z")).strip(),
            covariate_events=tuple(raw.get("covariate_events", ())),
        )


@dataclass(frozen=True)
class PreExperimentCovariate:
    """Leakage-free pre-experiment baseline summary strictly prior to layer_effective_from."""

    corp_user_id: str
    cutoff_ts_utc: str
    pre_order_count: int
    pre_avg_amount_cny: float
    pre_refund_rate: float
    fenced_post_events: int
    stratum_tag: str


@dataclass(frozen=True)
class LayerRoutingDecision:
    """Assignment result for one orthogonal experiment layer."""

    layer_id: str
    epoch_id: str
    domain_id: str
    arm_id: str
    slot: int
    is_control: bool
    reverted_fallback: bool
    plan_digest: str
    retained_from_epoch_id: str | None = None
    retention_kind: str = "NONE"
    fallback_cause: str = "NONE"


@dataclass(frozen=True)
class CrossArmMigrationRecord:
    """Immutable audit record for a corp unit whose arm changed between two epochs."""

    migration_id: str
    layer_id: str
    corp_user_id: str
    from_epoch_id: str
    from_arm_id: str
    to_epoch_id: str
    to_arm_id: str
    migration_kind: str
    plan_digest: str
    detail: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class ExpansionStickinessPlan:
    """Result of checking whether a new epoch is a pure traffic expansion of its predecessor."""

    layer_id: str
    predecessor_epoch_id: str
    successor_epoch_id: str
    pure_expansion: bool
    window_contiguous: bool
    code_version_changed: bool
    expanded_arms: tuple[str, ...]
    inherited_arms: tuple[str, ...]
    successor_effective_from: str
    successor_effective_to: str
    reason: str


@dataclass(frozen=True)
class OrthoGridSnapshot:
    """Complete multi-layer orthogonal routing outcome for one booking request."""

    request_id: str
    corp_user_id: str
    active_domain_id: str
    plan_digest: str
    cache_hit: bool
    covariate: PreExperimentCovariate
    decisions: tuple[LayerRoutingDecision, ...]
