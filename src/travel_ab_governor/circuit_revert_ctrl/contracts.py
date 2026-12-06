"""Contracts for automated experiment circuit-breaker evaluation and rollback tickets."""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass(frozen=True)
class BreakerEvaluationDecision:
    """Priority-ordered decision combining SRM and refund spike signals."""

    epoch_id: str
    layer_id: str
    should_revert: bool
    trigger_reason: str
    priority_rank: int
    evidence_codes: tuple[str, ...] = field(default_factory=tuple)


@dataclass(frozen=True)
class CircuitRevertTicket:
    """Immutable ticket issued when an experiment epoch is rolled back to 100% control."""

    ticket_id: str
    epoch_id: str
    layer_id: str
    trigger_reason: str
    new_status: str
    lock_version: int
    journal_seq: int
    invalidated_plans: int
    evidence_codes: tuple[str, ...] = field(default_factory=tuple)
