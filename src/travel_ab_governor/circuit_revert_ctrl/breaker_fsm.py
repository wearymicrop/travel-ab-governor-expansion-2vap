"""Priority-deterministic circuit breaker FSM rules for SRM and refund surge triggers."""

from __future__ import annotations

import hashlib

from travel_ab_governor.flight_epoch_store.contracts import LayerEpochRecord
from travel_ab_governor.ratio_srm_checker.contracts import SrmCheckReport
from travel_ab_governor.refund_spike_watch.contracts import RefundSpikeReport

from .contracts import BreakerEvaluationDecision


def evaluate_breaker_triggers(
    epoch: LayerEpochRecord,
    *,
    srm_report: SrmCheckReport | None = None,
    refund_report: RefundSpikeReport | None = None,
    auto_revert_on_srm: bool = True,
    auto_revert_on_refund: bool = True,
) -> BreakerEvaluationDecision:
    """Evaluate circuit-breaker conditions in fixed priority order independent of call order."""
    evidence: list[str] = []
    if refund_report is not None:
        evidence.extend(refund_report.reason_codes)
    if srm_report is not None:
        evidence.extend(srm_report.reason_codes)

    if epoch.status == "REVERTED":
        return BreakerEvaluationDecision(
            epoch_id=epoch.epoch_id,
            layer_id=epoch.layer_id,
            should_revert=False,
            trigger_reason="ALREADY_REVERTED",
            priority_rank=0,
            evidence_codes=tuple(sorted(set(evidence))),
        )

    if auto_revert_on_refund and refund_report is not None and refund_report.breach_detected:
        arms_str = ",".join(refund_report.breached_arms)
        return BreakerEvaluationDecision(
            epoch_id=epoch.epoch_id,
            layer_id=epoch.layer_id,
            should_revert=True,
            trigger_reason=f"REFUND_SPIKE_BREACH:{arms_str}",
            priority_rank=1,
            evidence_codes=tuple(sorted(set(evidence))),
        )

    if auto_revert_on_srm and srm_report is not None and srm_report.srm_breached:
        return BreakerEvaluationDecision(
            epoch_id=epoch.epoch_id,
            layer_id=epoch.layer_id,
            should_revert=True,
            trigger_reason=f"SRM_BREACH:p={srm_report.p_value:.2e}",
            priority_rank=2,
            evidence_codes=tuple(sorted(set(evidence))),
        )

    return BreakerEvaluationDecision(
        epoch_id=epoch.epoch_id,
        layer_id=epoch.layer_id,
        should_revert=False,
        trigger_reason="HEALTHY",
        priority_rank=99,
        evidence_codes=tuple(sorted(set(evidence))),
    )


def compute_hysteresis_streak(
    recent_severities: list[str] | tuple[str, ...],
    required_consecutive_warns: int = 3,
) -> tuple[bool, int]:
    """Check whether consecutive WARN windows justify preemptive circuit opening."""
    streak = 0
    for sev in reversed(recent_severities):
        if sev in {"WARN", "BREACH"}:
            streak += 1
        else:
            break
    return streak >= max(1, required_consecutive_warns), streak


def summarize_revert_impact(
    epoch: LayerEpochRecord,
    trigger_reason: str,
) -> dict[str, object]:
    """Compute traffic share shifted back to control upon circuit opening."""
    treatment_weight = sum(a.weight for a in epoch.arms if not a.is_control)
    control_arms = [a.arm_id for a in epoch.arms if a.is_control]
    return {
        "epoch_id": epoch.epoch_id,
        "layer_id": epoch.layer_id,
        "trigger_reason": trigger_reason,
        "reclaimed_treatment_share": round(treatment_weight, 6),
        "fallback_control_arm": control_arms[0] if control_arms else "control",
        "arm_count": len(epoch.arms),
    }


def build_revert_ticket_id(epoch_id: str, lock_version: int, journal_seq: int) -> str:
    """Generate deterministic ticket ID for an executed circuit-breaker rollback."""
    digest = hashlib.sha256(f"{epoch_id}:{lock_version}:{journal_seq}".encode("utf-8")).hexdigest()[:12]
    return f"REV-{digest}"
