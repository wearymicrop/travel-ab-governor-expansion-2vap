"""Contracts for flight and hotel refund/reschedule surge monitoring."""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass(frozen=True)
class ArmRefundInput:
    """Observed booking and refund telemetry for one experiment arm."""

    arm_id: str
    bookings: int
    refunds: int
    order_amounts_cny: tuple[float, ...] = field(default_factory=tuple)
    is_control: bool = False


@dataclass(frozen=True)
class ArmSpikeAssessment:
    """Per-arm refund surge evaluation relative to control."""

    arm_id: str
    bookings: int
    refunds: int
    refund_rate: float
    z_score_vs_control: float
    stabilized_log_odds_ratio: float
    amount_mean_cny: float
    amount_std_cny: float
    severity: str
    reason_codes: tuple[str, ...] = field(default_factory=tuple)


@dataclass(frozen=True)
class RefundSpikeReport:
    """Layer-wide refund surge check report."""

    epoch_id: str
    layer_id: str
    control_arm_id: str
    control_refund_rate: float
    breach_detected: bool
    highest_severity: str
    breached_arms: tuple[str, ...]
    assessments: tuple[ArmSpikeAssessment, ...]
    reason_codes: tuple[str, ...] = field(default_factory=tuple)
