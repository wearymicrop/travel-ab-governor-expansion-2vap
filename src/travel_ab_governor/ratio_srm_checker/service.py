"""Service facade for chi-square SRM detection, Welford arm stats, and softmax weights."""

from __future__ import annotations

from typing import Mapping, Sequence

from travel_ab_governor.trip_hash_assigner.contracts import LayerAllocationPlan

from .contracts import SrmCheckReport, WelfordMetricSummary
from .srm_detector import evaluate_srm, stable_logsumexp, stable_softmax, welford_arm_summary


class RatioSrmCheckerService:
    """Monitors experiment traffic balance and arm metric dispersion."""

    def __init__(
        self,
        *,
        p_value_alpha: float = 0.001,
        min_total_exposures: int = 30,
        variance_eps: float = 1e-9,
    ) -> None:
        self.p_value_alpha = p_value_alpha
        self.min_total_exposures = min_total_exposures
        self.variance_eps = variance_eps

    def check_srm(
        self,
        *,
        epoch_id: str,
        plan: LayerAllocationPlan,
        observed_counts: Mapping[str, int],
        stock_counts: Mapping[str, int] | None = None,
        new_counts: Mapping[str, int] | None = None,
        predecessor_weights: Mapping[str, float | int] | None = None,
    ) -> SrmCheckReport:
        """Evaluate chi-square SRM p-value against planned Hamilton slots."""
        return evaluate_srm(
            epoch_id=epoch_id,
            plan=plan,
            observed_counts=observed_counts,
            alpha=self.p_value_alpha,
            min_total_exposures=self.min_total_exposures,
            stock_counts=stock_counts,
            new_counts=new_counts,
            predecessor_weights=predecessor_weights,
        )

    def summarize_arm_metric(self, arm_id: str, observations: Sequence[float]) -> WelfordMetricSummary:
        """Compute Welford online mean/variance/std for an arm's metric stream."""
        return welford_arm_summary(arm_id, observations, variance_eps=self.variance_eps)

    def compute_arm_posterior_weights(self, log_scores: Sequence[float]) -> dict[str, object]:
        """Compute numerically stable logsumexp and softmax posterior weights."""
        lse = stable_logsumexp(log_scores)
        probs = stable_softmax(log_scores)
        return {"logsumexp": lse, "probabilities": probs}
