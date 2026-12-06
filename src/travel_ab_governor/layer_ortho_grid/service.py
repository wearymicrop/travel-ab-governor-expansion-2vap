"""Service facade for orthogonal multi-layer traffic routing with digest caching."""

from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import Any, Mapping, Sequence

from travel_ab_governor.core import AbEpochStore
from travel_ab_governor.flight_epoch_store.contracts import LayerEpochRecord
from travel_ab_governor.flight_epoch_store.service import FlightEpochStoreService
from travel_ab_governor.trip_hash_assigner.contracts import LayerAllocationPlan, UnitBucketHit
from travel_ab_governor.trip_hash_assigner.service import TripHashAssignerService

from .contracts import (
    BookingTrafficRequest,
    CrossArmMigrationRecord,
    ExpansionStickinessPlan,
    LayerRoutingDecision,
    OrthoGridSnapshot,
)
from .ortho_router import (
    assess_expansion_stickiness,
    build_migration_id,
    compute_grid_plan_digest,
    fence_pre_experiment_covariates,
    select_mutually_exclusive_domain,
    validate_domain_dependency_dag,
)


def _parse_ts(ts: str) -> datetime:
    cleaned = ts.strip()
    if cleaned.endswith("Z"):
        cleaned = cleaned[:-1] + "+00:00"
    dt = datetime.fromisoformat(cleaned)
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _window_covers(epoch: LayerEpochRecord, request_ts: str) -> bool:
    """Return True when request_ts falls inside the epoch half-open UTC window."""
    try:
        ts = _parse_ts(request_ts)
        return _parse_ts(epoch.effective_from) <= ts < _parse_ts(epoch.effective_to)
    except ValueError:
        return False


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
        self._mem_expansion: dict[tuple[str, str], ExpansionStickinessPlan] = {}
        self._pin_validated: set[tuple[str, str, str]] = set()

    def verify_domain_dag(self, edges: Sequence[tuple[str, str]]) -> tuple[str, ...]:
        """Validate domain/layer hierarchy graph has no cycles."""
        return validate_domain_dependency_dag(edges)

    # ------------------------------------------------------------------ plans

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

    def _build_plan(self, epoch: LayerEpochRecord) -> LayerAllocationPlan:
        """Build one Hamilton plan directly from an epoch definition."""
        return self._hasher.build_plan(epoch.layer_id, epoch.layer_salt, epoch.arms)

    # ------------------------------------------------------------- expansion

    def find_predecessor_epoch(self, successor: LayerEpochRecord) -> LayerEpochRecord | None:
        """Find the RETIRED epoch whose window ends exactly where successor begins."""
        peers = [
            ep
            for ep in self._epoch_svc.list_epochs(successor.layer_id)
            if ep.epoch_id != successor.epoch_id and ep.status == "RETIRED"
        ]
        matching = [ep for ep in peers if _window_contiguous(ep, successor)]
        if not matching:
            return None
        return sorted(matching, key=lambda e: (e.effective_from, e.epoch_id))[-1]

    def assess_expansion(
        self,
        predecessor_epoch_id: str,
        successor_epoch_id: str,
        *,
        code_version_changed: bool | None = None,
    ) -> ExpansionStickinessPlan:
        """Classify whether successor is a pure quota expansion of predecessor."""
        key = (predecessor_epoch_id, successor_epoch_id)
        cached = self._mem_expansion.get(key)
        if cached is not None:
            return cached

        predecessor = self._epoch_svc.get_epoch(predecessor_epoch_id)
        successor = self._epoch_svc.get_epoch(successor_epoch_id)
        if predecessor is None:
            raise KeyError(f"EPOCH_NOT_FOUND: {predecessor_epoch_id}")
        if successor is None:
            raise KeyError(f"EPOCH_NOT_FOUND: {successor_epoch_id}")

        pred_plan = self._build_plan(predecessor)
        succ_plan = self._build_plan(successor)
        version_changed = (
            code_version_changed
            if code_version_changed is not None
            else self._code_version_changed(predecessor, successor)
        )
        plan = assess_expansion_stickiness(
            predecessor=predecessor,
            successor=successor,
            predecessor_slots={r.arm_id: r.slot_count for r in pred_plan.ranges},
            successor_slots={r.arm_id: r.slot_count for r in succ_plan.ranges},
            code_version_changed=version_changed,
        )
        self._mem_expansion[key] = plan
        return plan

    def _code_version_changed(
        self,
        predecessor: LayerEpochRecord,
        successor: LayerEpochRecord,
    ) -> bool:
        """Return True when the governor code version advanced between the two epochs."""
        stamp_key = f"code_version_at_epoch::{successor.epoch_id}"
        seen = self._store.get_state(stamp_key)
        if seen is not None:
            return seen != self._code_version
        pred_key = f"code_version_at_epoch::{predecessor.epoch_id}"
        pred_seen = self._store.get_state(pred_key)
        return pred_seen is not None and pred_seen != self._code_version

    def record_code_version(self, epoch_id: str, code_version: str | None = None) -> None:
        """Persist the code version that activated/witnessed a specific epoch."""
        self._store.put_state(f"code_version_at_epoch::{epoch_id}", code_version or self._code_version)

    # ---------------------------------------------------------------- routing

    def route_request(self, req: BookingTrafficRequest) -> OrthoGridSnapshot:
        """Assign a booking request across orthogonal active layers and handle reverted layers."""
        all_epochs = self._epoch_svc.list_epochs()
        active_epochs = [ep for ep in all_epochs if ep.status == "ACTIVE"]

        # Reverted layers with no replacement ACTIVE epoch fall back to their control arm.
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
            min(ep.effective_from for ep in active_epochs) if active_epochs else req.request_ts
        )
        covariate = fence_pre_experiment_covariates(
            req.corp_user_id,
            req.covariate_events,
            earliest_effective,
        )

        decisions: list[LayerRoutingDecision] = []
        for layer_id in sorted({ep.layer_id for ep in active_epochs} | set(reverted_layers)):
            applicable = self._resolve_epoch(layer_id, active_epochs, req.request_ts)
            if applicable is None:
                decisions.append(
                    self._build_control_fallback(
                        layer_id, active_epochs, reverted_layers, plan_digest, req
                    )
                )
                continue
            if applicable.domain_id != chosen_domain:
                continue
            decision = self._route_in_window(req, applicable, plans[layer_id], plan_digest)
            decisions.append(decision)

        return OrthoGridSnapshot(
            request_id=req.request_id,
            corp_user_id=req.corp_user_id,
            active_domain_id=chosen_domain,
            plan_digest=plan_digest,
            cache_hit=cache_hit,
            covariate=covariate,
            decisions=tuple(decisions),
        )

    def _resolve_epoch(
        self,
        layer_id: str,
        active_epochs: Sequence[LayerEpochRecord],
        request_ts: str,
    ) -> LayerEpochRecord | None:
        """Pick the ACTIVE epoch in a layer whose half-open window contains request_ts."""
        candidates = [ep for ep in active_epochs if ep.layer_id == layer_id and _window_covers(ep, request_ts)]
        if not candidates:
            return None
        return sorted(candidates, key=lambda e: (e.effective_from, e.epoch_id))[-1]

    def _control_arm_of(self, epochs: Sequence[LayerEpochRecord]) -> str:
        """Return the deterministic control arm id from a set of epoch definitions."""
        for ep in epochs:
            for arm in ep.arms:
                if arm.is_control:
                    return arm.arm_id
        return "control"

    def _build_control_fallback(
        self,
        layer_id: str,
        active_epochs: Sequence[LayerEpochRecord],
        reverted_layers: Mapping[str, LayerEpochRecord],
        plan_digest: str,
        req: BookingTrafficRequest,
    ) -> LayerRoutingDecision:
        """Fall back an out-of-window or reverted layer to 100% control and audit pin loss."""
        if layer_id in reverted_layers:
            rev_ep = reverted_layers[layer_id]
            cause = "REVERTED"
            ctrl_arm = self._control_arm_of([rev_ep])
            epoch_id = rev_ep.epoch_id
            domain_id = rev_ep.domain_id
            reverted = True
        else:
            layer_epochs = [ep for ep in active_epochs if ep.layer_id == layer_id]
            template = sorted(layer_epochs, key=lambda e: (e.effective_from, e.epoch_id))[-1]
            cause = "OUT_OF_WINDOW"
            ctrl_arm = self._control_arm_of(layer_epochs)
            epoch_id = template.epoch_id
            domain_id = template.domain_id
            reverted = False
        self._invalidate_layer_pins(layer_id, cause, epoch_id, plan_digest)
        return LayerRoutingDecision(
            layer_id=layer_id,
            epoch_id=epoch_id,
            domain_id=domain_id,
            arm_id=ctrl_arm,
            slot=0,
            is_control=True,
            reverted_fallback=reverted,
            plan_digest=plan_digest,
            fallback_cause=cause,
        )

    def _route_in_window(
        self,
        req: BookingTrafficRequest,
        epoch: LayerEpochRecord,
        plan: LayerAllocationPlan,
        plan_digest: str,
    ) -> LayerRoutingDecision:
        """Route one in-window layer, applying pure-expansion sticky retention where valid."""
        natural = self._hasher.assign_unit(req.corp_user_id, plan)
        decision = LayerRoutingDecision(
            layer_id=epoch.layer_id,
            epoch_id=epoch.epoch_id,
            domain_id=epoch.domain_id,
            arm_id=natural.arm_id,
            slot=natural.slot,
            is_control=natural.is_control,
            reverted_fallback=False,
            plan_digest=plan_digest,
        )

        carry_over = self._reconcile_layer_pins(epoch, plan, plan_digest)
        pin = self._store.get_sticky_pin(epoch.layer_id, req.corp_user_id)
        if pin is not None:
            retained_arm = str(pin["arm_id"])
            if retained_arm == natural.arm_id:
                return decision
            return self._retain_or_migrate(
                req, epoch, plan, natural, plan_digest,
                from_epoch_id=str(pin["source_epoch_id"]), prior_arm=retained_arm,
                kind="PURE_EXPANSION_STICKY",
            )

        if not carry_over:
            return decision
        predecessor = self.find_predecessor_epoch(epoch)
        if predecessor is None:
            return decision
        assessment = self.assess_expansion(predecessor.epoch_id, epoch.epoch_id)
        if not assessment.pure_expansion:
            return decision
        pred_plan = self._build_plan(predecessor)
        pred_hit = self._hasher.assign_unit(req.corp_user_id, pred_plan)
        if pred_hit.arm_id == natural.arm_id or pred_hit.arm_id not in assessment.expanded_arms:
            return decision
        prior_spec = next((a for a in predecessor.arms if a.arm_id == pred_hit.arm_id), None)
        if prior_spec is None or prior_spec.is_control:
            return decision
        return self._retain_or_migrate(
            req, epoch, plan, natural, plan_digest,
            from_epoch_id=predecessor.epoch_id, prior_arm=pred_hit.arm_id,
            kind="PURE_EXPANSION_STICKY",
        )

    def _retain_or_migrate(
        self,
        req: BookingTrafficRequest,
        epoch: LayerEpochRecord,
        plan: LayerAllocationPlan,
        natural: UnitBucketHit,
        plan_digest: str,
        *,
        from_epoch_id: str,
        prior_arm: str,
        kind: str,
    ) -> LayerRoutingDecision:
        """Keep a prior non-control arm when it survives the new plan; otherwise record the move."""
        arm_spec = next((a for a in epoch.arms if a.arm_id == prior_arm), None)
        retainable = arm_spec is not None and not arm_spec.is_control
        if not retainable:
            self._store.delete_sticky_pins([(epoch.layer_id, req.corp_user_id)])
            self._emit_migration(
                epoch, req.corp_user_id, from_epoch_id, prior_arm, natural.arm_id,
                epoch.epoch_id, "RETENTION_DENIED_MIGRATE", plan_digest,
                detail={"reason": "ARM_NOT_IN_SUCCESSOR"},
            )
            return LayerRoutingDecision(
                layer_id=epoch.layer_id,
                epoch_id=epoch.epoch_id,
                domain_id=epoch.domain_id,
                arm_id=natural.arm_id,
                slot=natural.slot,
                is_control=natural.is_control,
                reverted_fallback=False,
                plan_digest=plan_digest,
                retained_from_epoch_id=None,
                retention_kind="RETENTION_DENIED",
            )

        retained_range = next(r for r in plan.ranges if r.arm_id == prior_arm)
        self._store.put_sticky_pins(
            [
                {
                    "layer_id": epoch.layer_id,
                    "corp_user_id": req.corp_user_id,
                    "arm_id": prior_arm,
                    "pinned_epoch_id": epoch.epoch_id,
                    "source_epoch_id": from_epoch_id,
                }
            ]
        )
        self._emit_migration(
            epoch, req.corp_user_id, from_epoch_id, prior_arm, prior_arm,
            epoch.epoch_id, kind, plan_digest,
            detail={
                "natural_arm_id": natural.arm_id,
                "cross_arm_move": natural.arm_id != prior_arm,
                "retained_slot": retained_range.start_slot,
            },
        )
        return LayerRoutingDecision(
            layer_id=epoch.layer_id,
            epoch_id=epoch.epoch_id,
            domain_id=epoch.domain_id,
            arm_id=prior_arm,
            slot=retained_range.start_slot,
            is_control=False,
            reverted_fallback=False,
            plan_digest=plan_digest,
            retained_from_epoch_id=from_epoch_id,
            retention_kind=kind,
        )

    # ------------------------------------------------------------ pin hygiene

    def _reconcile_layer_pins(
        self,
        epoch: LayerEpochRecord,
        plan: LayerAllocationPlan,
        plan_digest: str,
    ) -> bool:
        """Carry forward or invalidate all pins for a layer under its newly active plan.

        Returns True when the transition into this epoch is a pure quota expansion, meaning pins
        minted under the prior epoch whose arm still exists may be re-bound rather than dropped.
        """
        key = (epoch.layer_id, epoch.epoch_id, plan_digest)
        carry_over = self._is_pure_expansion_in(epoch)
        if key in self._pin_validated:
            return carry_over
        self._pin_validated.add(key)

        available = {r.arm_id for r in plan.ranges}
        non_control = {a.arm_id for a in epoch.arms if not a.is_control}
        for pin in self._store.list_sticky_pins(epoch.layer_id):
            pinned_epoch = str(pin["pinned_epoch_id"])
            arm = str(pin["arm_id"])
            if pinned_epoch == epoch.epoch_id:
                continue
            if carry_over and arm in available and arm in non_control:
                self._store.put_sticky_pins(
                    [
                        {
                            "layer_id": epoch.layer_id,
                            "corp_user_id": str(pin["corp_user_id"]),
                            "arm_id": arm,
                            "pinned_epoch_id": epoch.epoch_id,
                            "source_epoch_id": str(pin["source_epoch_id"]),
                        }
                    ]
                )
                continue
            self._store.delete_sticky_pins([(epoch.layer_id, str(pin["corp_user_id"]))])
            lost_cause = "ARM_REMOVED" if (carry_over and arm not in available) else "EPOCH_PUSHED"
            self._emit_migration(
                None, str(pin["corp_user_id"]), str(pin["source_epoch_id"]), arm,
                "<recompute>", epoch.epoch_id, "PIN_INVALIDATED_STRICT", plan_digest,
                layer_id=epoch.layer_id,
                detail={"pinned_epoch_id": pinned_epoch, "cause": lost_cause, "pure_expansion": carry_over},
            )
        return carry_over

    def _is_pure_expansion_in(self, epoch: LayerEpochRecord) -> bool:
        """Return True when epoch is a pure quota expansion of its contiguous RETIRED predecessor."""
        predecessor = self.find_predecessor_epoch(epoch)
        if predecessor is None:
            return False
        return self.assess_expansion(predecessor.epoch_id, epoch.epoch_id).pure_expansion

    def _invalidate_layer_pins(
        self,
        layer_id: str,
        cause: str,
        current_epoch_id: str,
        plan_digest: str,
    ) -> None:
        """Delete every pin in a layer after an invalidation trigger, recording each rebind."""
        key = (layer_id, f"__invalidate__::{cause}", plan_digest, current_epoch_id)
        if key in self._pin_validated:
            return
        self._pin_validated.add(key)
        pins = self._store.list_sticky_pins(layer_id)
        if not pins:
            return
        self._store.delete_sticky_pins([(str(p["layer_id"]), str(p["corp_user_id"])) for p in pins])
        kind = "REVERTED_CONTROL" if cause == "REVERTED" else "PIN_INVALIDATED_STRICT"
        for pin in pins:
            self._emit_migration(
                None, str(pin["corp_user_id"]), str(pin["source_epoch_id"]), str(pin["arm_id"]),
                "<recompute>" if kind != "REVERTED_CONTROL" else "<control>",
                current_epoch_id, kind, plan_digest,
                layer_id=layer_id,
                detail={"cause": cause},
            )

    # --------------------------------------------------------------- ledger

    def _emit_migration(
        self,
        epoch: LayerEpochRecord | None,
        corp_user_id: str,
        from_epoch_id: str,
        from_arm_id: str,
        to_arm_id: str,
        to_epoch_id: str,
        kind: str,
        plan_digest: str,
        *,
        layer_id: str | None = None,
        detail: Mapping[str, Any] | None = None,
    ) -> CrossArmMigrationRecord:
        """Append one decision record to the immutable migration ledger."""
        resolved_layer = layer_id or (epoch.layer_id if epoch is not None else "unknown")
        migration = CrossArmMigrationRecord(
            migration_id=build_migration_id(
                resolved_layer, corp_user_id, from_epoch_id, to_epoch_id, kind
            ),
            layer_id=resolved_layer,
            corp_user_id=corp_user_id,
            from_epoch_id=from_epoch_id,
            from_arm_id=from_arm_id,
            to_epoch_id=to_epoch_id,
            to_arm_id=to_arm_id,
            migration_kind=kind,
            plan_digest=plan_digest,
            detail=dict(detail or {}),
        )
        self._store.append_migration(
            {
                "migration_id": migration.migration_id,
                "layer_id": migration.layer_id,
                "corp_user_id": migration.corp_user_id,
                "from_epoch_id": migration.from_epoch_id,
                "from_arm_id": migration.from_arm_id,
                "to_epoch_id": migration.to_epoch_id,
                "to_arm_id": migration.to_arm_id,
                "migration_kind": migration.migration_kind,
                "plan_digest": migration.plan_digest,
                "detail": migration.detail,
            }
        )
        return migration

    def fetch_migrations(
        self,
        *,
        layer_id: str | None = None,
        corp_user_id: str | None = None,
        limit: int = 200,
    ) -> list[CrossArmMigrationRecord]:
        """Expose the append-only cross-arm migration ledger as typed records."""
        rows = self._store.read_migrations(layer_id=layer_id, corp_user_id=corp_user_id, limit=limit)
        return [
            CrossArmMigrationRecord(
                migration_id=str(r["migration_id"]),
                layer_id=str(r["layer_id"]),
                corp_user_id=str(r["corp_user_id"]),
                from_epoch_id=str(r["from_epoch_id"]),
                from_arm_id=str(r["from_arm_id"]),
                to_epoch_id=str(r["to_epoch_id"]),
                to_arm_id=str(r["to_arm_id"]),
                migration_kind=str(r["migration_kind"]),
                plan_digest=str(r["plan_digest"]),
                detail=json.loads(str(r["detail_json"] or "{}")),
            )
            for r in rows
        ]


def _window_contiguous(predecessor: LayerEpochRecord, successor: LayerEpochRecord) -> bool:
    """Return True when successor starts exactly at predecessor's half-open window end."""
    try:
        return _parse_ts(predecessor.effective_to) == _parse_ts(successor.effective_from)
    except ValueError:
        return False
