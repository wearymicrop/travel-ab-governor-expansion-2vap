"""Contracts for sample ratio mismatch checks and online Welford guardrail statistics."""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass(frozen=True)
class WelfordMetricSummary:
    """Single-pass Welford mean, variance, and stabilized std for one experiment arm."""

    arm_id: str
    sample_count: int
    mean: float
    variance: float
    std: float
    zero_variance_guarded: bool


@dataclass(frozen=True)
class SrmArmBreakdown:
    """Expected vs observed exposure breakdown for one arm."""

    arm_id: str
    expected_ratio: float
    expected_count: float
    observed_count: int
    chi2_component: float
    zero_exposure: bool


@dataclass(frozen=True)
class SrmCheckReport:
    """Chi-square Sample Ratio Mismatch diagnostic report for one experiment layer."""

    epoch_id: str
    layer_id: str
    total_observed: int
    degrees_of_freedom: int
    chi2_statistic: float
    p_value: float
    srm_breached: bool
    status_code: str
    breakdowns: tuple[SrmArmBreakdown, ...]
    reason_codes: tuple[str, ...] = field(default_factory=tuple)
    stock_observed: int = 0
    new_observed: int = 0
    stock_chi2_statistic: float = 0.0
    stock_p_value: float = 1.0
    stock_breached: bool = False
    new_split_breached: bool = False
    cohort_separation_enabled: bool = False
    stock_breakdowns: tuple[SrmArmBreakdown, ...] = field(default_factory=tuple)
    new_breakdowns: tuple[SrmArmBreakdown, ...] = field(default_factory=tuple)
