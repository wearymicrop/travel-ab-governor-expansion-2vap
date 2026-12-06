"""Service facade for refund/reschedule surge detection across experiment arms."""

from __future__ import annotations

from typing import Any, Mapping

from travel_ab_governor.flight_epoch_store.contracts import LayerEpochRecord
from travel_ab_governor.ratio_srm_checker.service import RatioSrmCheckerService

from .contracts import ArmRefundInput, RefundSpikeReport
from .spike_guard import assess_refund_spikes, stabilized_log_odds_ratio


class RefundSpikeWatchService:
    """Evaluates per-arm refund rate spikes relative to control baseline."""

    def __init__(
        self,
        srm_service: RatioSrmCheckerService,
        *,
        z_warn: float = 2.0,
        z_breach: float = 3.0,
        absolute_rate_cap: float = 0.25,
        min_arm_bookings: int = 20,
        log_odds_clip: float = 500.0,
        variance_eps: float = 1e-9,
    ) -> None:
        self._srm = srm_service
        self.z_warn = z_warn
        self.z_breach = z_breach
        self.absolute_rate_cap = absolute_rate_cap
        self.min_arm_bookings = min_arm_bookings
        self.log_odds_clip = log_odds_clip
        self.variance_eps = variance_eps

    def inspect_epoch_refunds(
        self,
        epoch: LayerEpochRecord,
        telemetry_by_arm: Mapping[str, Mapping[str, Any]],
    ) -> RefundSpikeReport:
        """Analyze refund telemetry for all arms defined in epoch."""
        inputs: list[ArmRefundInput] = []
        for arm in epoch.arms:
            raw = telemetry_by_arm.get(arm.arm_id, {})
            inputs.append(
                ArmRefundInput(
                    arm_id=arm.arm_id,
                    bookings=int(raw.get("bookings", 0)),
                    refunds=int(raw.get("refunds", 0)),
                    order_amounts_cny=tuple(float(x) for x in raw.get("order_amounts_cny", ())),
                    is_control=arm.is_control,
                )
            )
        return assess_refund_spikes(
            epoch_id=epoch.epoch_id,
            layer_id=epoch.layer_id,
            arms=inputs,
            srm_service=self._srm,
            z_warn=self.z_warn,
            z_breach=self.z_breach,
            absolute_rate_cap=self.absolute_rate_cap,
            min_arm_bookings=self.min_arm_bookings,
            log_odds_clip=self.log_odds_clip,
            variance_eps=self.variance_eps,
        )

    def compute_log_odds_ratio(
        self,
        treat_refunds: int,
        treat_bookings: int,
        ctrl_refunds: int,
        ctrl_bookings: int,
    ) -> float:
        """Compute stabilized Haldane-Anscombe log-odds ratio."""
        return stabilized_log_odds_ratio(
            treat_refunds,
            treat_bookings,
            ctrl_refunds,
            ctrl_bookings,
            clip_bound=self.log_odds_clip,
        )
