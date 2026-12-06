"""Contracts for deterministic traffic bucketing and Hamilton slot allocation."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class ArmWeightSpec:
    """Traffic allocation specification for one experiment arm."""

    arm_id: str
    weight: float
    is_control: bool = False


@dataclass(frozen=True)
class BucketRange:
    """Half-open integer slot interval [start_slot, end_slot) assigned to an arm."""

    arm_id: str
    start_slot: int
    end_slot: int
    slot_count: int
    is_control: bool


@dataclass(frozen=True)
class LayerAllocationPlan:
    """Exact conserved slot table summing to total_slots across a layer's arms."""

    layer_id: str
    layer_salt: str
    total_slots: int
    ranges: tuple[BucketRange, ...]
    slot_sum: int


@dataclass(frozen=True)
class UnitBucketHit:
    """Deterministic bucket assignment for a single user/corp unit."""

    corp_user_id: str
    layer_id: str
    slot: int
    arm_id: str
    is_control: bool
