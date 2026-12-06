"""Contracts for experiment layer epochs, effective windows, and atomic transitions."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from travel_ab_governor.trip_hash_assigner.contracts import ArmWeightSpec

ALLOWED_EPOCH_STATUSES = frozenset({"DRAFT", "STAGED", "ACTIVE", "REVERTED", "RETIRED"})


@dataclass(frozen=True)
class LayerEpochRecord:
    """Versioned experiment layer epoch configuration."""

    epoch_id: str
    layer_id: str
    domain_id: str
    layer_salt: str
    status: str
    effective_from: str
    effective_to: str
    arms: tuple[ArmWeightSpec, ...]
    epoch_digest: str
    lock_version: int = 1
    revert_reason: str = ""

    def to_dict(self) -> dict[str, Any]:
        """Serialize epoch record to JSON-safe dictionary."""
        return {
            "epoch_id": self.epoch_id,
            "layer_id": self.layer_id,
            "domain_id": self.domain_id,
            "layer_salt": self.layer_salt,
            "status": self.status,
            "effective_from": self.effective_from,
            "effective_to": self.effective_to,
            "arms": [
                {"arm_id": a.arm_id, "weight": a.weight, "is_control": a.is_control}
                for a in self.arms
            ],
            "epoch_digest": self.epoch_digest,
            "lock_version": self.lock_version,
            "revert_reason": self.revert_reason,
        }


@dataclass(frozen=True)
class EpochOverlapDiagnostic:
    """Diagnostic emitted when two non-retired epochs in the same layer overlap in UTC."""

    layer_id: str
    epoch_a: str
    epoch_b: str
    overlap_from: str
    overlap_to: str
    reason_code: str = "EPOCH_WINDOW_OVERLAP"


@dataclass(frozen=True)
class EpochTransitionReceipt:
    """Receipt emitted after CAS atomic promotion or circuit revert of an experiment epoch."""

    epoch_id: str
    layer_id: str
    new_status: str
    lock_version: int
    journal_seq: int
    invalidated_plans: int
    epoch_digest: str
