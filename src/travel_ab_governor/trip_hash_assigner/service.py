"""Service facade for deterministic salted bucketing and Hamilton slot conservation."""

from __future__ import annotations

from typing import Sequence

from .contracts import ArmWeightSpec, LayerAllocationPlan, UnitBucketHit
from .salted_hasher import allocate_hamilton_slots, assign_unit_to_layer, summarize_slot_occupancy


class TripHashAssignerService:
    """Builds exact-sum slot plans and assigns traffic deterministically per salted layer."""

    def __init__(self, total_slots: int = 10000) -> None:
        self.total_slots = total_slots

    def build_plan(
        self,
        layer_id: str,
        layer_salt: str,
        arms: Sequence[ArmWeightSpec],
    ) -> LayerAllocationPlan:
        """Compute Hamilton largest-remainder slot ranges summing strictly to total_slots."""
        return allocate_hamilton_slots(
            layer_id=layer_id,
            layer_salt=layer_salt,
            arms=arms,
            total_slots=self.total_slots,
        )

    def assign_unit(self, corp_user_id: str, plan: LayerAllocationPlan) -> UnitBucketHit:
        """Assign one corp_user_id deterministically into plan."""
        return assign_unit_to_layer(corp_user_id, plan)

    def check_cross_layer_orthogonality(
        self,
        unit_ids: Sequence[str],
        plan_a: LayerAllocationPlan,
        plan_b: LayerAllocationPlan,
    ) -> dict[str, object]:
        """Compute joint contingency table and verify multi-arm dispersion across two layers."""
        counts: dict[tuple[str, str], int] = {}
        for uid in unit_ids:
            hit_a = self.assign_unit(uid, plan_a)
            hit_b = self.assign_unit(uid, plan_b)
            pair = (hit_a.arm_id, hit_b.arm_id)
            counts[pair] = counts.get(pair, 0) + 1
        return {
            "layer_a": plan_a.layer_id,
            "layer_b": plan_b.layer_id,
            "unit_count": len(unit_ids),
            "distinct_cells_populated": len(counts),
            "cell_counts": {f"{k[0]}|{k[1]}": v for k, v in sorted(counts.items())},
        }

    def measure_empirical_shares(
        self,
        unit_ids: Sequence[str],
        plan: LayerAllocationPlan,
    ) -> dict[str, float]:
        """Compute empirical allocation ratios across a sample of corp_user_ids."""
        return summarize_slot_occupancy(unit_ids, plan)
