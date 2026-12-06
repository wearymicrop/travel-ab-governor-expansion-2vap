"""Top-level governor orchestrator coordinating bucketing, epochs, SRM, refund watch, and verdicts."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Mapping

from travel_ab_governor.circuit_revert_ctrl import CircuitRevertCtrlService
from travel_ab_governor.core import AbEpochStore
from travel_ab_governor.flight_epoch_store import EpochTransitionReceipt, FlightEpochStoreService
from travel_ab_governor.layer_ortho_grid import BookingTrafficRequest, LayerOrthoGridService
from travel_ab_governor.ratio_srm_checker import RatioSrmCheckerService
from travel_ab_governor.refund_spike_watch import RefundSpikeWatchService
from travel_ab_governor.trip_hash_assigner import TripHashAssignerService

from .contracts import GovernanceCycleSummary, TrafficSplitVerdict, VerdictLedgerRow
from .verdict_ledger import commit_split_verdict, parse_verdict_rows


class TravelAbVerdictService:
    """Wires all seven A/B experiment governor subsystems along a strict DAG."""

    def __init__(self, db_path: str | Path, policy: dict[str, Any]) -> None:
        self.policy = policy
        self.store = AbEpochStore(db_path)
        self.hasher = TripHashAssignerService(total_slots=int(policy.get("total_slots", 10000)))
        self.epochs = FlightEpochStoreService(self.store)
        self.grid = LayerOrthoGridService(self.store, self.epochs, self.hasher, policy)

        srm_cfg = policy.get("srm", {})
        self.srm = RatioSrmCheckerService(
            p_value_alpha=float(srm_cfg.get("p_value_alpha", 0.001)),
            min_total_exposures=int(srm_cfg.get("min_total_exposures", 30)),
            variance_eps=float(srm_cfg.get("variance_eps", 1e-9)),
        )
        ref_cfg = policy.get("refund_guard", {})
        self.refund_watch = RefundSpikeWatchService(
            self.srm,
            z_warn=float(ref_cfg.get("z_score_warn", 2.0)),
            z_breach=float(ref_cfg.get("z_score_breach", 3.0)),
            absolute_rate_cap=float(ref_cfg.get("absolute_rate_cap", 0.25)),
            min_arm_bookings=int(ref_cfg.get("min_arm_bookings", 20)),
            log_odds_clip=float(ref_cfg.get("log_odds_clip", 500.0)),
            variance_eps=float(srm_cfg.get("variance_eps", 1e-9)),
        )
        brk_cfg = policy.get("breaker", {})
        self.breaker = CircuitRevertCtrlService(
            self.epochs,
            auto_revert_on_srm=bool(brk_cfg.get("auto_revert_on_srm", True)),
            auto_revert_on_refund=bool(brk_cfg.get("auto_revert_on_refund", True)),
        )

    def seed_epochs(self, epoch_defs: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Register initial experiment epochs idempotently."""
        out: list[dict[str, Any]] = []
        for item in epoch_defs:
            existing = self.epochs.get_epoch(str(item["epoch_id"]))
            if existing is not None:
                out.append(existing.to_dict())
                continue
            created = self.epochs.register_epoch(
                epoch_id=str(item["epoch_id"]),
                layer_id=str(item["layer_id"]),
                domain_id=str(item.get("domain_id", "core_booking_domain")),
                layer_salt=str(item["layer_salt"]),
                status=str(item["status"]),
                effective_from=str(item["effective_from"]),
                effective_to=str(item["effective_to"]),
                arms=item["arms"],
            )
            out.append(created.to_dict())
        return out

    def split_request(self, raw_req: dict[str, Any] | BookingTrafficRequest) -> TrafficSplitVerdict:
        """Assign a booking request across orthogonal layers and persist verdict to WAL."""
        req = raw_req if isinstance(raw_req, BookingTrafficRequest) else BookingTrafficRequest.from_dict(raw_req)
        snapshot = self.grid.route_request(req)
        return commit_split_verdict(self.store, snapshot)

    def split_batch(self, requests: list[dict[str, Any]]) -> list[TrafficSplitVerdict]:
        """Process a batch of booking requests deterministically."""
        return [self.split_request(r) for r in requests]

    def advance_layer_epoch(self, epoch_id: str, expected_lock: int) -> EpochTransitionReceipt:
        """Promote a staged epoch to ACTIVE and invalidate stale orthogonal grid caches."""
        receipt = self.epochs.advance_epoch(epoch_id, expected_lock)
        self.grid.record_code_version(epoch_id)
        return receipt

    def run_guardrail_cycle(
        self,
        *,
        epoch_id: str,
        srm_observed_counts: Mapping[str, int],
        arm_refund_telemetry: Mapping[str, Mapping[str, Any]],
        stock_exposure_counts: Mapping[str, int] | None = None,
        new_split_counts: Mapping[str, int] | None = None,
    ) -> GovernanceCycleSummary:
        """Run SRM + refund spike checks and trigger automatic WAL rollback if breached."""
        epoch = self.epochs.get_epoch(epoch_id)
        if epoch is None:
            raise KeyError(f"EPOCH_NOT_FOUND: {epoch_id}")

        plan = self.hasher.build_plan(epoch.layer_id, epoch.layer_salt, epoch.arms)
        predecessor_weights = self._predecessor_weights(epoch_id)
        srm_report = self.srm.check_srm(
            epoch_id=epoch.epoch_id,
            plan=plan,
            observed_counts=srm_observed_counts,
            stock_counts=stock_exposure_counts,
            new_counts=new_split_counts,
            predecessor_weights=predecessor_weights,
        )
        refund_report = self.refund_watch.inspect_epoch_refunds(epoch, arm_refund_telemetry)
        ticket = self.breaker.evaluate_and_revert(
            epoch.epoch_id,
            expected_lock=epoch.lock_version,
            srm_report=srm_report,
            refund_report=refund_report,
        )
        ticket_dict = None
        if ticket is not None:
            ticket_dict = {
                "ticket_id": ticket.ticket_id,
                "epoch_id": ticket.epoch_id,
                "layer_id": ticket.layer_id,
                "trigger_reason": ticket.trigger_reason,
                "new_status": ticket.new_status,
                "lock_version": ticket.lock_version,
                "journal_seq": ticket.journal_seq,
                "invalidated_plans": ticket.invalidated_plans,
                "evidence_codes": list(ticket.evidence_codes),
            }

        return GovernanceCycleSummary(
            epoch_id=epoch.epoch_id,
            layer_id=epoch.layer_id,
            srm_status=srm_report.status_code,
            srm_p_value=srm_report.p_value,
            refund_severity=refund_report.highest_severity,
            reverted=ticket is not None,
            revert_ticket=ticket_dict,
            srm_stock_status=srm_report.status_code if srm_report.cohort_separation_enabled else "",
            stock_p_value=srm_report.stock_p_value,
            new_split_breached=srm_report.new_split_breached,
            stock_breached=srm_report.stock_breached,
        )

    def _predecessor_weights(self, epoch_id: str) -> dict[str, float]:
        """Return the predecessor plan's slot counts as stock's expected bucket proportions."""
        epoch = self.epochs.get_epoch(epoch_id)
        if epoch is None:
            return {}
        predecessor = self.grid.find_predecessor_epoch(epoch)
        if predecessor is None:
            return {}
        pred = self.hasher.build_plan(predecessor.layer_id, predecessor.layer_salt, predecessor.arms)
        return {r.arm_id: float(r.slot_count) for r in pred.ranges}

    def fetch_migrations(self, *, layer_id: str | None = None, corp_user_id: str | None = None, limit: int = 200):
        """List append-only cross-arm migration audit records."""
        return self.grid.fetch_migrations(layer_id=layer_id, corp_user_id=corp_user_id, limit=limit)

    def fetch_verdicts(self, limit: int = 50) -> list[VerdictLedgerRow]:
        """List recent persisted traffic split verdicts."""
        return parse_verdict_rows(self.store.read_verdicts(limit=limit))
