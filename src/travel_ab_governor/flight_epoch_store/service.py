"""Service facade for managing experiment layer epochs with WAL CAS protection."""

from __future__ import annotations

import json
from typing import Any

from travel_ab_governor.core import AbEpochStore
from travel_ab_governor.trip_hash_assigner.contracts import ArmWeightSpec

from .contracts import ALLOWED_EPOCH_STATUSES, EpochOverlapDiagnostic, EpochTransitionReceipt, LayerEpochRecord
from .epoch_catalog import compute_epoch_digest, deserialize_epoch, find_layer_window_overlaps, parse_utc_iso


class FlightEpochStoreService:
    """Manages experiment layer epoch registration, window overlap verification, and CAS transitions."""

    def __init__(self, store: AbEpochStore) -> None:
        self._store = store

    def register_epoch(
        self,
        *,
        epoch_id: str,
        layer_id: str,
        domain_id: str,
        layer_salt: str,
        status: str,
        effective_from: str,
        effective_to: str,
        arms: list[dict[str, Any]] | tuple[ArmWeightSpec, ...],
        expected_lock: int | None = None,
        allow_overlap: bool = False,
    ) -> LayerEpochRecord:
        """Validate effective window, compute digest, and persist epoch in AbEpochStore."""
        if status not in ALLOWED_EPOCH_STATUSES:
            raise ValueError(f"UNKNOWN_EPOCH_STATUS: {status}")
        start_dt = parse_utc_iso(effective_from)
        end_dt = parse_utc_iso(effective_to)
        if start_dt >= end_dt:
            raise ValueError(f"INVALID_EPOCH_WINDOW: {epoch_id} start >= end")

        parsed_arms = tuple(
            a if isinstance(a, ArmWeightSpec) else ArmWeightSpec(
                arm_id=str(a["arm_id"]),
                weight=float(a["weight"]),
                is_control=bool(a.get("is_control", False)),
            )
            for a in arms
        )
        if not any(a.is_control for a in parsed_arms):
            raise ValueError(f"MISSING_CONTROL_ARM: epoch={epoch_id}")

        digest = compute_epoch_digest(
            epoch_id=epoch_id,
            layer_id=layer_id,
            domain_id=domain_id,
            layer_salt=layer_salt,
            arms=parsed_arms,
        )
        start_iso = start_dt.strftime("%Y-%m-%dT%H:%M:%SZ")
        end_iso = end_dt.strftime("%Y-%m-%dT%H:%M:%SZ")
        candidate = LayerEpochRecord(
            epoch_id=epoch_id,
            layer_id=layer_id,
            domain_id=domain_id,
            layer_salt=layer_salt,
            status=status,
            effective_from=start_iso,
            effective_to=end_iso,
            arms=parsed_arms,
            epoch_digest=digest,
            lock_version=expected_lock or 1,
        )

        if not allow_overlap and status not in {"RETIRED", "REVERTED"}:
            peers = [ep for ep in self.list_epochs(layer_id) if ep.epoch_id != epoch_id]
            overlaps = find_layer_window_overlaps(peers + [candidate])
            if overlaps:
                ov = overlaps[0]
                raise ValueError(
                    f"{ov.reason_code}: {ov.epoch_a} overlaps {ov.epoch_b} "
                    f"[{ov.overlap_from}, {ov.overlap_to})"
                )

        new_lock = self._store.save_epoch(
            epoch_id=epoch_id,
            layer_id=layer_id,
            domain_id=domain_id,
            layer_salt=layer_salt,
            status=status,
            effective_from=start_iso,
            effective_to=end_iso,
            arms_json=json.dumps(
                [{"arm_id": a.arm_id, "weight": a.weight, "is_control": a.is_control} for a in parsed_arms],
                sort_keys=True,
            ),
            epoch_digest=digest,
            expected_lock=expected_lock,
        )
        return LayerEpochRecord(
            epoch_id=candidate.epoch_id,
            layer_id=candidate.layer_id,
            domain_id=candidate.domain_id,
            layer_salt=candidate.layer_salt,
            status=candidate.status,
            effective_from=candidate.effective_from,
            effective_to=candidate.effective_to,
            arms=candidate.arms,
            epoch_digest=candidate.epoch_digest,
            lock_version=new_lock,
        )

    def advance_epoch(self, epoch_id: str, expected_lock: int) -> EpochTransitionReceipt:
        """Atomically promote an epoch to ACTIVE via CAS lock_version check."""
        outcome = self._store.transition_epoch_atomic(
            epoch_id=epoch_id,
            target_status="ACTIVE",
            expected_lock=expected_lock,
        )
        return EpochTransitionReceipt(
            epoch_id=outcome.epoch_id,
            layer_id=outcome.layer_id,
            new_status=outcome.status,
            lock_version=outcome.lock_version,
            journal_seq=outcome.journal_seq,
            invalidated_plans=outcome.invalidated_plans,
            epoch_digest=outcome.epoch_digest,
        )

    def revert_epoch(self, epoch_id: str, expected_lock: int, reason: str) -> EpochTransitionReceipt:
        """Atomically revert an ACTIVE epoch to REVERTED (100% control fallback)."""
        outcome = self._store.transition_epoch_atomic(
            epoch_id=epoch_id,
            target_status="REVERTED",
            expected_lock=expected_lock,
            revert_reason=reason,
        )
        return EpochTransitionReceipt(
            epoch_id=outcome.epoch_id,
            layer_id=outcome.layer_id,
            new_status=outcome.status,
            lock_version=outcome.lock_version,
            journal_seq=outcome.journal_seq,
            invalidated_plans=outcome.invalidated_plans,
            epoch_digest=outcome.epoch_digest,
        )

    def list_epochs(self, layer_id: str | None = None) -> list[LayerEpochRecord]:
        """Return all layer epochs optionally filtered by layer_id."""
        return [deserialize_epoch(r) for r in self._store.query_epochs(layer_id)]

    def get_epoch(self, epoch_id: str) -> LayerEpochRecord | None:
        """Fetch one epoch by epoch_id."""
        row = self._store.query_epoch(epoch_id)
        return deserialize_epoch(row) if row else None

    def get_active_epochs(self) -> list[LayerEpochRecord]:
        """Return all currently ACTIVE epochs across all layers."""
        return [ep for ep in self.list_epochs() if ep.status == "ACTIVE"]

    def audit_window_overlaps(self, layer_id: str | None = None) -> list[EpochOverlapDiagnostic]:
        """Check for any half-open UTC window overlaps across epochs."""
        return find_layer_window_overlaps(self.list_epochs(layer_id))
