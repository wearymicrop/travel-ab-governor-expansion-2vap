"""Stabilized two-proportion z-score, clipped log-odds, and empty-arm refund surge math."""

from __future__ import annotations

import math
from typing import Sequence

from travel_ab_governor.ratio_srm_checker.service import RatioSrmCheckerService

from .contracts import ArmRefundInput, ArmSpikeAssessment, RefundSpikeReport


def stabilized_log_odds_ratio(
    treat_refunds: int,
    treat_bookings: int,
    ctrl_refunds: int,
    ctrl_bookings: int,
    *,
    clip_bound: float = 500.0,
) -> float:
    """Compute Haldane-Anscombe corrected log-odds ratio clipped safely within [-clip, clip]."""
    a = max(0, treat_refunds) + 0.5
    b = max(0, treat_bookings - treat_refunds) + 0.5
    c = max(0, ctrl_refunds) + 0.5
    d = max(0, ctrl_bookings - ctrl_refunds) + 0.5
    raw = math.log((a * d) / (b * c))
    return max(-clip_bound, min(clip_bound, raw))


def assess_refund_spikes(
    *,
    epoch_id: str,
    layer_id: str,
    arms: Sequence[ArmRefundInput],
    srm_service: RatioSrmCheckerService,
    z_warn: float = 2.0,
    z_breach: float = 3.0,
    absolute_rate_cap: float = 0.25,
    min_arm_bookings: int = 20,
    log_odds_clip: float = 500.0,
    variance_eps: float = 1e-9,
) -> RefundSpikeReport:
    """Evaluate all treatment arms against control for flight/hotel refund surge."""
    if not arms:
        return RefundSpikeReport(
            epoch_id=epoch_id,
            layer_id=layer_id,
            control_arm_id="control",
            control_refund_rate=0.0,
            breach_detected=False,
            highest_severity="NONE",
            breached_arms=(),
            assessments=(),
            reason_codes=("EMPTY_ARM_TELEMETRY",),
        )

    ctrl = next((a for a in arms if a.is_control), arms[0])
    if ctrl.bookings <= 0:
        return RefundSpikeReport(
            epoch_id=epoch_id,
            layer_id=layer_id,
            control_arm_id=ctrl.arm_id,
            control_refund_rate=0.0,
            breach_detected=False,
            highest_severity="NONE",
            breached_arms=(),
            assessments=(),
            reason_codes=("ZERO_CONTROL_BOOKINGS",),
        )

    ctrl_rate = max(0.0, min(1.0, ctrl.refunds / ctrl.bookings))
    assessments: list[ArmSpikeAssessment] = []
    breached_arms: list[str] = []
    global_reasons: list[str] = []
    highest = "NONE"

    for arm in arms:
        reasons: list[str] = []
        welford_amt = srm_service.summarize_arm_metric(arm.arm_id, arm.order_amounts_cny)
        if arm.bookings <= 0:
            reasons.append("ZERO_BOOKING_ARM")
            global_reasons.append("ZERO_BOOKING_ARM")
            assessments.append(
                ArmSpikeAssessment(
                    arm_id=arm.arm_id,
                    bookings=0,
                    refunds=0,
                    refund_rate=0.0,
                    z_score_vs_control=0.0,
                    stabilized_log_odds_ratio=0.0,
                    amount_mean_cny=welford_amt.mean,
                    amount_std_cny=welford_amt.std,
                    severity="NONE",
                    reason_codes=tuple(reasons),
                )
            )
            continue

        arm_rate = max(0.0, min(1.0, arm.refunds / arm.bookings))
        if arm.arm_id == ctrl.arm_id:
            assessments.append(
                ArmSpikeAssessment(
                    arm_id=arm.arm_id,
                    bookings=arm.bookings,
                    refunds=arm.refunds,
                    refund_rate=round(arm_rate, 6),
                    z_score_vs_control=0.0,
                    stabilized_log_odds_ratio=0.0,
                    amount_mean_cny=welford_amt.mean,
                    amount_std_cny=welford_amt.std,
                    severity="NONE",
                    reason_codes=(),
                )
            )
            continue

        pooled_p = (arm.refunds + ctrl.refunds) / (arm.bookings + ctrl.bookings)
        se = math.sqrt(max(variance_eps, pooled_p * (1.0 - pooled_p) * (1.0 / arm.bookings + 1.0 / ctrl.bookings)))
        z_score = (arm_rate - ctrl_rate) / se
        lor = stabilized_log_odds_ratio(
            arm.refunds,
            arm.bookings,
            ctrl.refunds,
            ctrl.bookings,
            clip_bound=log_odds_clip,
        )

        severity = "NONE"
        if arm.bookings < min_arm_bookings:
            reasons.append("BELOW_MIN_BOOKINGS")
        elif z_score >= z_breach or arm_rate >= absolute_rate_cap:
            severity = "BREACH"
            breached_arms.append(arm.arm_id)
            reasons.append("REFUND_SPIKE_BREACH")
            global_reasons.append("REFUND_SPIKE_BREACH")
            highest = "BREACH"
        elif z_score >= z_warn:
            severity = "WARN"
            reasons.append("REFUND_SPIKE_WARN")
            global_reasons.append("REFUND_SPIKE_WARN")
            if highest == "NONE":
                highest = "WARN"

        assessments.append(
            ArmSpikeAssessment(
                arm_id=arm.arm_id,
                bookings=arm.bookings,
                refunds=arm.refunds,
                refund_rate=round(arm_rate, 6),
                z_score_vs_control=round(z_score, 6),
                stabilized_log_odds_ratio=round(lor, 6),
                amount_mean_cny=welford_amt.mean,
                amount_std_cny=welford_amt.std,
                severity=severity,
                reason_codes=tuple(sorted(set(reasons))),
            )
        )

    return RefundSpikeReport(
        epoch_id=epoch_id,
        layer_id=layer_id,
        control_arm_id=ctrl.arm_id,
        control_refund_rate=round(ctrl_rate, 6),
        breach_detected=len(breached_arms) > 0,
        highest_severity=highest,
        breached_arms=tuple(breached_arms),
        assessments=tuple(assessments),
        reason_codes=tuple(sorted(set(global_reasons))),
    )
