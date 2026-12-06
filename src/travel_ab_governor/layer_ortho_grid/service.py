"""Service facade for orthogonal multi-layer traffic routing with digest caching."""

from __future__ import annotations

import json
from typing import Any, Sequence

from travel_ab_governor.core import AbEpochStore
from travel_ab_governor.flight_epoch_store.contracts import LayerEpochRecord
from travel_ab_governor.flight_epoch_store.service import FlightEpochStoreService
from travel_ab_governor.trip_hash_assigner.contracts import LayerAllocationPlan
from travel_ab_governor.trip_hash_assigner.service import TripHashAssignerService

from .contracts import BookingTrafficRequest, LayerRoutingDecision, OrthoGridSnapshot
from .ortho_router import (
    compute_grid_plan_digest,
    fence_pre_experiment_covariates,
    select_mutually_exclusive_domain,
    validate_domain_dependency_dag,
)


class LayerOrthoGridService:
    """Routes booking requests across orthogonal layers while enforcing mutual exclusion & fences."""

    def __init__(
        self,
        store: AbEpochStore,
        epoch_svc: FlightEpochStoreService,
        hasher: TripHashAssignerService,
        policy: dict[str, Any],
    ) -> None:
        self._store = store
        self._epoch_svc = epoch_svc
        self._hasher = hasher
        self._policy = policy
        self._code_version = str(policy.get("code_version", "2026.12.02"))
        self._mem_plans: dict[str, tuple[str, dict[str, LayerAllocationPlan]]] = {}

    def verify_domain_dag(self, edges: Sequence[tuple[str, str]]) -> tuple[str, ...]:
        """Validate domain/layer hierarchy graph has no cycles."""
        return validate_domain_dependency_dag(edges)

    def _get_or_build_plans(
        self,
        epochs: Sequence[LayerEpochRecord],
        plan_digest: str,
    ) -> tuple[dict[str, LayerAllocationPlan], bool]:
        """Retrieve cached slot allocation plans for plan_digest or rebuild from epochs."""
        cache_key = "active_ortho_grid"
        mem = self._mem_plans.get(cache_key)
        if mem is not None and mem[0] == plan_digest:
            return mem[1], True

        db_hit = self._store.get_cached_plan(cache_key, plan_digest)
        if db_hit is not None:
            raw_plans = json.loads(str(db_hit["plan_json"]))
            rebuilt: dict[str, LayerAllocationPlan] = {}
            for ep in epochs:
                if ep.layer_id in raw_plans:
                    rebuilt[ep.layer_id] = self._hasher.build_plan(ep.layer_id, ep.layer_salt, ep.arms)
            self._mem_plans[cache_key] = (plan_digest, rebuilt)
            return rebuilt, True

        plans: dict[str, LayerAllocationPlan] = {}
        serialized: dict[str, Any] = {}
        for ep in epochs:
            plan = self._hasher.build_plan(ep.layer_id, ep.layer_salt, ep.arms)
            plans[ep.layer_id] = plan
            serialized[ep.layer_id] = [
                {"arm_id": r.arm_id, "start_slot": r.start_slot, "end_slot": r.end_slot}
                for r in plan.ranges
            ]

        self._mem_plans.clear()
        self._mem_plans[cache_key] = (plan_digest, plans)
        self._store.put_cached_plan(
            plan_key=cache_key,
            plan_digest=plan_digest,
            layer_id="all_layers",
            plan_json=json.dumps(serialized, sort_keys=True),
        )
        return plans, False

    def route_request(self, req: BookingTrafficRequest) -> OrthoGridSnapshot:
        """Assign a booking request across orthogonal active layers and handle reverted layers."""
        all_epochs = self._epoch_svc.list_epochs()
        active_epochs = [ep for ep in all_epochs if ep.status == "ACTIVE"]

        # Identify layers whose most recent epoch was REVERTED without a replacement ACTIVE epoch
        active_layer_ids = {ep.layer_id for ep in active_epochs}
        reverted_layers: dict[str, LayerEpochRecord] = {}
        for ep in all_epochs:
            if ep.layer_id not in active_layer_ids and ep.status == "REVERTED":
                reverted_layers[ep.layer_id] = ep

        relevant_epochs = active_epochs + list(reverted_layers.values())
        plan_digest = compute_grid_plan_digest(
            code_version=self._code_version,
            epochs=relevant_epochs,
            policy=self._policy,
        )
        plans, cache_hit = self._get_or_build_plans(active_epochs, plan_digest)

        domains = [ep.domain_id for ep in active_epochs] or ["core_booking_domain"]
        chosen_domain = select_mutually_exclusive_domain(req.corp_user_id, domains)

        earliest_effective = (
            min(ep.effective_from for ep in active_epochs)
            if active_epochs
            else req.request_ts
        )
        covariate = fence_pre_experiment_covariates(
            req.corp_user_id,
            req.covariate_events,
            earliest_effective,
        )

        decisions: list[LayerRoutingDecision] = []
        for ep in sorted(active_epochs, key=lambda e: e.layer_id):
            if ep.domain_id != chosen_domain:
                continue
            plan = plans[ep.layer_id]
            hit = self._hasher.assign_unit(req.corp_user_id, plan)
            decisions.append(
                LayerRoutingDecision(
                    layer_id=ep.layer_id,
                    epoch_id=ep.epoch_id,
                    domain_id=ep.domain_id,
                    arm_id=hit.arm_id,
                    slot=hit.slot,
                    is_control=hit.is_control,
                    reverted_fallback=False,
                    plan_digest=plan_digest,
                )
            )

        for layer_id, rev_ep in sorted(reverted_layers.items()):
            ctrl_arm = next((a.arm_id for a in rev_ep.arms if a.is_control), "control")
            decisions.append(
                LayerRoutingDecision(
                    layer_id=layer_id,
                    epoch_id=rev_ep.epoch_id,
                    domain_id=rev_ep.domain_id,
                    arm_id=ctrl_arm,
                    slot=0,
                    is_control=True,
                    reverted_fallback=True,
                    plan_digest=plan_digest,
                )
            )

        return OrthoGridSnapshot(
            request_id=req.request_id,
            corp_user_id=req.corp_user_id,
            active_domain_id=chosen_domain,
            plan_digest=plan_digest,
            cache_hit=cache_hit,
            covariate=covariate,
            decisions=tuple(decisions),
        )
