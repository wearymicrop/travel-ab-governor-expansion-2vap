"""SHA-256 salted Murmur-mix 64-bit bucketing and Hamilton largest-remainder slot allocator."""

from __future__ import annotations

import hashlib
import math
from typing import Sequence

from .contracts import ArmWeightSpec, BucketRange, LayerAllocationPlan, UnitBucketHit


def murmur_fmix64(val: int) -> int:
    """Apply MurmurHash3 64-bit finalizer avalanche mixing."""
    h = val & 0xFFFFFFFFFFFFFFFF
    h ^= h >> 33
    h = (h * 0xFF51AFD7ED558CCD) & 0xFFFFFFFFFFFFFFFF
    h ^= h >> 33
    h = (h * 0xC4CEB9FE1A85EC53) & 0xFFFFFFFFFFFFFFFF
    h ^= h >> 33
    return h


def deterministic_slot(corp_user_id: str, layer_salt: str, total_slots: int = 10000) -> int:
    """Map (corp_user_id, layer_salt) deterministically into [0, total_slots)."""
    if total_slots <= 0:
        raise ValueError("INVALID_TOTAL_SLOTS: must be positive")
    material = f"{layer_salt}::{corp_user_id}".encode("utf-8")
    digest = hashlib.sha256(material).digest()
    raw_u64 = int.from_bytes(digest[:8], "big")
    mixed = murmur_fmix64(raw_u64 ^ int.from_bytes(digest[8:16], "big"))
    return mixed % total_slots


def allocate_hamilton_slots(
    layer_id: str,
    layer_salt: str,
    arms: Sequence[ArmWeightSpec],
    total_slots: int = 10000,
) -> LayerAllocationPlan:
    """Allocate integer bucket slots via Hamilton largest-remainder method conserving total_slots."""
    if not arms:
        raise ValueError(f"EMPTY_ARM_SPEC: layer={layer_id}")
    if total_slots <= 0:
        raise ValueError("INVALID_TOTAL_SLOTS: must be positive")

    cleaned: list[tuple[ArmWeightSpec, float]] = []
    weight_sum = 0.0
    seen_ids: set[str] = set()
    for arm in arms:
        if arm.arm_id in seen_ids:
            raise ValueError(f"DUPLICATE_ARM_ID: {arm.arm_id}")
        seen_ids.add(arm.arm_id)
        w = float(arm.weight)
        if math.isnan(w) or math.isinf(w) or w < 0.0:
            raise ValueError(f"INVALID_ARM_WEIGHT: {arm.arm_id}={arm.weight}")
        cleaned.append((arm, w))
        weight_sum += w

    if weight_sum <= 0.0:
        raise ValueError(f"ZERO_TOTAL_ARM_WEIGHT: layer={layer_id}")

    exact_quotas: list[tuple[int, ArmWeightSpec, int, float]] = []
    floor_sum = 0
    for idx, (arm, w) in enumerate(cleaned):
        quota = (w / weight_sum) * total_slots
        base = int(math.floor(quota))
        remainder = quota - base
        exact_quotas.append((idx, arm, base, remainder))
        floor_sum += base

    leftover = total_slots - floor_sum
    # Largest remainder first; tie-break deterministically by arm_id then original order
    ranked = sorted(exact_quotas, key=lambda item: (-item[3], item[1].arm_id, item[0]))
    bonus_indices = {item[0] for item in ranked[:leftover]}

    ranges: list[BucketRange] = []
    cursor = 0
    for idx, arm, base, _ in exact_quotas:
        count = base + (1 if idx in bonus_indices else 0)
        end_slot = cursor + count
        ranges.append(
            BucketRange(
                arm_id=arm.arm_id,
                start_slot=cursor,
                end_slot=end_slot,
                slot_count=count,
                is_control=arm.is_control,
            )
        )
        cursor = end_slot

    return LayerAllocationPlan(
        layer_id=layer_id,
        layer_salt=layer_salt,
        total_slots=total_slots,
        ranges=tuple(ranges),
        slot_sum=cursor,
    )


def resolve_slot_to_arm(plan: LayerAllocationPlan, slot: int) -> BucketRange:
    """Locate the half-open [start_slot, end_slot) arm range containing slot."""
    for br in plan.ranges:
        if br.start_slot <= slot < br.end_slot:
            return br
    raise RuntimeError(f"SLOT_UNMAPPED: layer={plan.layer_id} slot={slot}")


def assign_unit_to_layer(corp_user_id: str, plan: LayerAllocationPlan) -> UnitBucketHit:
    """Assign a corp/user unit deterministically to one arm in plan."""
    slot = deterministic_slot(corp_user_id, plan.layer_salt, plan.total_slots)
    br = resolve_slot_to_arm(plan, slot)
    return UnitBucketHit(
        corp_user_id=corp_user_id,
        layer_id=plan.layer_id,
        slot=slot,
        arm_id=br.arm_id,
        is_control=br.is_control,
    )


def summarize_slot_occupancy(
    unit_ids: Sequence[str],
    plan: LayerAllocationPlan,
) -> dict[str, float]:
    """Compute empirical arm allocation shares for a batch of unit IDs."""
    if not unit_ids:
        return {r.arm_id: 0.0 for r in plan.ranges}
    counts: dict[str, int] = {r.arm_id: 0 for r in plan.ranges}
    for uid in unit_ids:
        hit = assign_unit_to_layer(uid, plan)
        counts[hit.arm_id] = counts.get(hit.arm_id, 0) + 1
    total = float(len(unit_ids))
    return {arm_id: round(cnt / total, 6) for arm_id, cnt in counts.items()}
