"""Service facade for automated circuit-breaker evaluation and CAS-guarded epoch rollback."""

from __future__ import annotations

from travel_ab_governor.flight_epoch_store.contracts import LayerEpochRecord
from travel_ab_governor.flight_epoch_store.service import FlightEpochStoreService
from travel_ab_governor.ratio_srm_checker.contracts import SrmCheckReport
from travel_ab_governor.refund_spike_watch.contracts import RefundSpikeReport

from .breaker_fsm import (
    build_revert_ticket_id,
    compute_hysteresis_streak,
    evaluate_breaker_triggers,
    summarize_revert_impact,
)
from .contracts import BreakerEvaluationDecision, CircuitRevertTicket


class CircuitRevertCtrlService:
    """Executes priority-ordered traffic rollback when SRM or refund spike thresholds breach."""

    def __init__(
        self,
        epoch_svc: FlightEpochStoreService,
        *,
        auto_revert_on_srm: bool = True,
        auto_revert_on_refund: bool = True,
    ) -> None:
        self._epoch_svc = epoch_svc
        self.auto_revert_on_srm = auto_revert_on_srm
        self.auto_revert_on_refund = auto_revert_on_refund

    def evaluate(
        self,
        epoch: LayerEpochRecord,
        *,
        srm_report: SrmCheckReport | None = None,
        refund_report: RefundSpikeReport | None = None,
    ) -> BreakerEvaluationDecision:
        """Determine whether epoch must revert and with what trigger reason."""
        return evaluate_breaker_triggers(
            epoch,
            srm_report=srm_report,
            refund_report=refund_report,
            auto_revert_on_srm=self.auto_revert_on_srm,
            auto_revert_on_refund=self.auto_revert_on_refund,
        )

    def evaluate_and_revert(
        self,
        epoch_id: str,
        *,
        expected_lock: int,
        srm_report: SrmCheckReport | None = None,
        refund_report: RefundSpikeReport | None = None,
    ) -> CircuitRevertTicket | None:
        """Evaluate signals and atomically revert epoch via WAL CAS if breached."""
        epoch = self._epoch_svc.get_epoch(epoch_id)
        if epoch is None:
            raise KeyError(f"EPOCH_NOT_FOUND: {epoch_id}")

        decision = self.evaluate(epoch, srm_report=srm_report, refund_report=refund_report)
        if not decision.should_revert:
            return None

        receipt = self._epoch_svc.revert_epoch(
            epoch_id=epoch_id,
            expected_lock=expected_lock,
            reason=decision.trigger_reason,
        )
        ticket_id = build_revert_ticket_id(epoch_id, receipt.lock_version, receipt.journal_seq)
        return CircuitRevertTicket(
            ticket_id=ticket_id,
            epoch_id=receipt.epoch_id,
            layer_id=receipt.layer_id,
            trigger_reason=decision.trigger_reason,
            new_status=receipt.new_status,
            lock_version=receipt.lock_version,
            journal_seq=receipt.journal_seq,
            invalidated_plans=receipt.invalidated_plans,
            evidence_codes=decision.evidence_codes,
        )

    def evaluate_with_hysteresis(
        self,
        epoch: LayerEpochRecord,
        recent_severities: list[str] | tuple[str, ...],
        *,
        required_consecutive_warns: int = 3,
        srm_report: SrmCheckReport | None = None,
        refund_report: RefundSpikeReport | None = None,
    ) -> dict[str, object]:
        """Combine immediate trigger rules with multi-window WARN hysteresis streak."""
        base = self.evaluate(epoch, srm_report=srm_report, refund_report=refund_report)
        warn_tripped, streak = compute_hysteresis_streak(
            recent_severities,
            required_consecutive_warns=required_consecutive_warns,
        )
        should_open = base.should_revert or (warn_tripped and epoch.status != "REVERTED")
        reason = base.trigger_reason if base.should_revert else (
            f"CONSECUTIVE_WARN_STREAK:{streak}" if warn_tripped else base.trigger_reason
        )
        impact = summarize_revert_impact(epoch, reason)
        return {
            "should_revert": should_open,
            "trigger_reason": reason,
            "warn_streak": streak,
            "impact": impact,
        }
