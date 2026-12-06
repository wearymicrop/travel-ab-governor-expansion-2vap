"""Deterministic salted hashing and Hamilton largest-remainder slot allocation subpackage."""

from .contracts import ArmWeightSpec, BucketRange, LayerAllocationPlan, UnitBucketHit
from .service import TripHashAssignerService

__all__ = [
    "ArmWeightSpec",
    "BucketRange",
    "LayerAllocationPlan",
    "TripHashAssignerService",
    "UnitBucketHit",
]
