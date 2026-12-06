"""Max-shifted logsumexp/softmax, Welford metric variance, and incomplete-gamma chi2 p-value."""

from __future__ import annotations

import math
from typing import Mapping, Sequence

from travel_ab_governor.trip_hash_assigner.contracts import ArmWeightSpec, LayerAllocationPlan
from travel_ab_governor.trip_hash_assigner.salted_hasher import allocate_hamilton_slots

from .contracts import SrmArmBreakdown, SrmCheckReport, WelfordMetricSummary


def stable_logsumexp(logits: Sequence[float]) -> float:
    """Compute log(sum(exp(x))) safely for extreme values up to +-500."""
    if not logits:
        return float("-inf")
    peak = max(float(v) for v in logits)
    if math.isinf(peak):
        return peak
    acc = sum(math.exp(float(v) - peak) for v in logits)
    return peak + math.log(acc)


def stable_softmax(logits: Sequence[float]) -> tuple[float, ...]:
    """Compute normalized probabilities invariant to constant shifts."""
    if not logits:
        return ()
    lse = stable_logsumexp(logits)
    probs = [math.exp(float(v) - lse) for v in logits]
    total = sum(probs)
    if total <= 0.0:
        u = 1.0 / len(logits)
        return tuple([u] * len(logits))
    return tuple(p / total for p in probs)


def welford_arm_summary(
    arm_id: str,
    observations: Sequence[float],
    variance_eps: float = 1e-9,
) -> WelfordMetricSummary:
    """Compute numerically stable Welford variance immune to 1e5 offset cancellation."""
    n = 0
    mean = 0.0
    m2 = 0.0
    eps = max(1e-12, float(variance_eps))

    for raw in observations:
        x = float(raw)
        if math.isnan(x) or math.isinf(x):
            continue
        n += 1
        d1 = x - mean
        mean += d1 / n
        d2 = x - mean
        m2 += d1 * d2

    if n == 0:
        return WelfordMetricSummary(
            arm_id=arm_id,
            sample_count=0,
            mean=0.0,
            variance=0.0,
            std=math.sqrt(eps),
            zero_variance_guarded=True,
        )

    var = max(0.0, m2 / n)
    std = math.sqrt(var + eps)
    return WelfordMetricSummary(
        arm_id=arm_id,
        sample_count=n,
        mean=round(mean, 8),
        variance=var,
        std=std,
        zero_variance_guarded=(var <= eps),
    )


def _gamma_lower_series(a: float, x: float) -> float:
    """Regularized lower incomplete gamma P(a, x) via series expansion."""
    ap = a
    term = 1.0 / a
    total = term
    for _ in range(300):
        ap += 1.0
        term *= x / ap
        total += term
        if abs(term) <= abs(total) * 1e-14:
            break
    log_pref = -x + a * math.log(x) - math.lgamma(a)
    return max(0.0, min(1.0, total * math.exp(log_pref)))


def _gamma_upper_cf(a: float, x: float) -> float:
    """Regularized upper incomplete gamma Q(a, x) via modified Lentz continued fraction."""
    tiny = 1e-300
    b = x + 1.0 - a
    c = 1.0 / tiny
    d = 1.0 / b if abs(b) > tiny else 1.0 / tiny
    h = d
    for i in range(1, 300):
        an = -i * (i - a)
        b += 2.0
        d = an * d + b
        if abs(d) < tiny:
            d = tiny
        c = b + an / c
        if abs(c) < tiny:
            c = tiny
        d = 1.0 / d
        delta = d * c
        h *= delta
        if abs(delta - 1.0) < 1e-14:
            break
    log_pref = -x + a * math.log(x) - math.lgamma(a)
    if log_pref < -700.0:
        return 0.0
    return max(0.0, min(1.0, math.exp(log_pref) * h))


def chi2_survival_pvalue(chi2_stat: float, df: int) -> float:
    """Compute exact upper-tail p-value P(Chi2_df >= chi2_stat) using stdlib math."""
    if df <= 0 or chi2_stat <= 0.0:
        return 1.0
    a = 0.5 * df
    x = 0.5 * chi2_stat
    if x < a + 1.0:
        return max(0.0, min(1.0, 1.0 - _gamma_lower_series(a, x)))
    return _gamma_upper_cf(a, x)


def _chi2_against_plan(
    plan: LayerAllocationPlan,
    observed_counts: Mapping[str, int],
    total_obs: int,
) -> tuple[float, tuple[SrmArmBreakdown, ...], list[str]]:
    """Compute chi-square statistic and per-arm breakdown for a fixed observed total."""
    chi2 = 0.0
    components: list[SrmArmBreakdown] = []
    reasons: list[str] = []
    for r in plan.ranges:
        exp_ratio = r.slot_count / plan.total_slots
        exp_cnt = total_obs * exp_ratio
        obs_cnt = max(0, int(observed_counts.get(r.arm_id, 0)))
        if obs_cnt == 0:
            reasons.append("ZERO_EXPOSURE_ARM")
        comp = ((obs_cnt - exp_cnt) ** 2) / exp_cnt if exp_cnt > 0.0 else 0.0
        chi2 += comp
        components.append(
            SrmArmBreakdown(
                arm_id=r.arm_id,
                expected_ratio=round(exp_ratio, 6),
                expected_count=round(exp_cnt, 4),
                observed_count=obs_cnt,
                chi2_component=round(comp, 6),
                zero_exposure=(obs_cnt == 0),
            )
        )
    return chi2, tuple(components), reasons


def build_plan_from_slots(
    layer_id: str,
    layer_salt: str,
    weights: Mapping[str, float | int],
    total_slots: int,
) -> LayerAllocationPlan:
    """Build a Hamilton-conserving plan from relative weights (e.g. incremental slot quotas)."""
    arms = [ArmWeightSpec(arm_id=str(k), weight=float(v), is_control=False) for k, v in weights.items()]
    if not arms:
        raise ValueError(f"EMPTY_ARM_SPEC: layer={layer_id}")
    return allocate_hamilton_slots(layer_id, layer_salt, arms, total_slots)


def evaluate_srm(
    *,
    epoch_id: str,
    plan: LayerAllocationPlan,
    observed_counts: Mapping[str, int],
    alpha: float = 0.001,
    min_total_exposures: int = 30,
    stock_counts: Mapping[str, int] | None = None,
    new_counts: Mapping[str, int] | None = None,
    predecessor_weights: Mapping[str, float | int] | None = None,
) -> SrmCheckReport:
    """Run Pearson chi-square SRM goodness-of-fit test against Hamilton slot proportions.

    When ``stock_counts``/``new_counts`` are supplied, retained *stock* exposure is judged against
    the plan proportions it was originally bucketed under (``predecessor_weights``), while
    incremental *new* traffic is judged against the current successor plan proportions. Judging
    stock against the absolute successor mix would make legitimate stickiness look like an SRM
    stop, so the two cohorts are always checked separately when supplied.
    """
    total_obs = sum(max(0, int(observed_counts.get(r.arm_id, 0))) for r in plan.ranges)
    df = max(0, len(plan.ranges) - 1)
    reasons: list[str] = []

    if total_obs == 0:
        breakdowns = tuple(
            SrmArmBreakdown(
                arm_id=r.arm_id,
                expected_ratio=round(r.slot_count / plan.total_slots, 6),
                expected_count=0.0,
                observed_count=0,
                chi2_component=0.0,
                zero_exposure=True,
            )
            for r in plan.ranges
        )
        return SrmCheckReport(
            epoch_id=epoch_id,
            layer_id=plan.layer_id,
            total_observed=0,
            degrees_of_freedom=df,
            chi2_statistic=0.0,
            p_value=1.0,
            srm_breached=False,
            status_code="EMPTY_EXPOSURE_WINDOW",
            breakdowns=breakdowns,
            reason_codes=("EMPTY_EXPOSURE_WINDOW",),
        )

    chi2, breakdowns_all, arm_reasons = _chi2_against_plan(plan, observed_counts, total_obs)
    reasons.extend(arm_reasons)

    if total_obs < min_total_exposures:
        reasons.append("INSUFFICIENT_EXPOSURE_SAMPLE")
        p_val = chi2_survival_pvalue(chi2, df)
        return SrmCheckReport(
            epoch_id=epoch_id,
            layer_id=plan.layer_id,
            total_observed=total_obs,
            degrees_of_freedom=df,
            chi2_statistic=round(chi2, 6),
            p_value=p_val,
            srm_breached=False,
            status_code="INSUFFICIENT_SAMPLE",
            breakdowns=breakdowns_all,
            reason_codes=tuple(sorted(set(reasons))),
        )

    sep_active = stock_counts is not None and new_counts is not None
    if sep_active:
        stock_obs = sum(max(0, int(stock_counts.get(r.arm_id, 0))) for r in plan.ranges)
        new_obs = sum(max(0, int(new_counts.get(r.arm_id, 0))) for r in plan.ranges)
        stock_weights = dict(predecessor_weights or {})
        stock_plan = plan
        if sum(max(0.0, float(w)) for w in stock_weights.values()) > 0.0:
            stock_plan = build_plan_from_slots(
                plan.layer_id, plan.layer_salt, stock_weights, plan.total_slots
            )
        stock_chi2, stock_bd, _stock_reasons = _chi2_against_plan(stock_plan, stock_counts or {}, stock_obs)
        stock_p = chi2_survival_pvalue(stock_chi2, df) if stock_obs > 0 else 1.0
        stock_breached = df > 0 and stock_obs >= min_total_exposures and stock_p < alpha

        new_chi2, new_bd, _new_reasons = _chi2_against_plan(plan, new_counts or {}, new_obs)
        new_p = chi2_survival_pvalue(new_chi2, df) if new_obs > 0 else 1.0
        new_breached = df > 0 and new_obs >= min_total_exposures and new_p < alpha

        if stock_breached:
            reasons.append("STOCK_EXPOSURE_IMBALANCE")
        if new_breached:
            reasons.append("NEW_SPLIT_IMBALANCE")
        # Retained stock is only compared to its original plan; only new-split drift stops a push.
        breached = new_breached and not stock_breached
        if breached:
            reasons.append("SRM_RATIO_MISMATCH_BREACH")
        status = "SRM_BREACH" if breached else ("SRM_STOCK_SKEW" if stock_breached else "SRM_PASS")
        return SrmCheckReport(
            epoch_id=epoch_id,
            layer_id=plan.layer_id,
            total_observed=total_obs,
            degrees_of_freedom=df,
            chi2_statistic=round(chi2, 6),
            p_value=chi2_survival_pvalue(chi2, df),
            srm_breached=breached,
            status_code=status,
            breakdowns=breakdowns_all,
            reason_codes=tuple(sorted(set(reasons))),
            stock_observed=stock_obs,
            new_observed=new_obs,
            stock_chi2_statistic=round(stock_chi2, 6),
            stock_p_value=stock_p,
            stock_breached=stock_breached,
            new_split_breached=new_breached,
            cohort_separation_enabled=True,
            stock_breakdowns=stock_bd,
            new_breakdowns=new_bd,
        )

    p_val = chi2_survival_pvalue(chi2, df)
    breached = df > 0 and p_val < alpha
    if breached:
        reasons.append("SRM_RATIO_MISMATCH_BREACH")
    return SrmCheckReport(
        epoch_id=epoch_id,
        layer_id=plan.layer_id,
        total_observed=total_obs,
        degrees_of_freedom=df,
        chi2_statistic=round(chi2, 6),
        p_value=p_val,
        srm_breached=breached,
        status_code="SRM_BREACH" if breached else "SRM_PASS",
        breakdowns=breakdowns_all,
        reason_codes=tuple(sorted(set(reasons))),
    )
