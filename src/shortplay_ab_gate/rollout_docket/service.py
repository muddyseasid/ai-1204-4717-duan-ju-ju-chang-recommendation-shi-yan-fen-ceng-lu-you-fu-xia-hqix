"""Orchestrating service for rollout/stop-loss dockets and cross-module version propagation."""

from __future__ import annotations

import time
from typing import Any

from ..audience_filter.contracts import ViewerProfile
from ..audience_filter.service import AudienceFilterService
from ..binge_guard.service import BingeGuardService
from ..core.gate_store import GateStore, load_policy_config
from ..domain_partition.contracts import DomainValidationError
from ..domain_partition.service import DomainPartitionService
from ..imbalance_probe.service import ImbalanceProbeService
from ..killswitch_engine.service import KillswitchService
from ..salt_router.contracts import RoutingRequest
from ..salt_router.service import SaltRouterService
from ..sequential_eval.service import SequentialEvalService
from .contracts import (
    DocketVerification,
    PropagationRecord,
    RolloutDocket,
    RolloutGateReport,
)
from .docket_ledger import (
    build_rollout_docket,
    decide_rollout_action,
    verify_docket_receipt,
)


class RolloutDocketService:
    """Coordinates M1..M6 to issue tamper-evident rollout approvals and emergency stop-loss dockets."""

    def __init__(self, store: GateStore, policy: dict[str, Any] | None = None) -> None:
        self.store = store
        self.policy = policy if policy is not None else load_policy_config()
        self.domains = DomainPartitionService(
            store, max_slots=int(self.policy.get("total_traffic_slots", 10000))
        )
        self.audience = AudienceFilterService(store, policy=self.policy)
        self.router = SaltRouterService(store, audience_service=self.audience, policy=self.policy)
        self.probe = ImbalanceProbeService(store, policy=self.policy)
        self.evaluator = SequentialEvalService(store, policy=self.policy)
        self.killswitch = KillswitchService(store, policy=self.policy)
        # M8: binge-chain aware viewer-cluster gate (dual-track SRM + cluster mSPRT).
        self.binge = BingeGuardService(store, policy=self.policy)

    def evaluate_and_issue_docket(
        self,
        *,
        domain_id: str,
        experiment_id: str,
        launch_ts: int,
        eval_end_ts: int,
        sample_viewers: list[ViewerProfile] | None = None,
        now_ts: int | None = None,
        binge_aware: bool | None = None,
    ) -> RolloutGateReport:
        """Execute full SRM + PIT mSPRT + killswitch + post-gate routing verification and issue docket.

        By default (policy ``binge_aware_gate`` != False) the gate uses the M8
        binge-chain viewer-cluster pipeline: SRM is decided on distinct randomized
        viewers (episode rows only diagnose activity depth) and the sequential band is
        computed on capped viewer clusters, so long binge tails cannot fake imbalance
        or prematurely satisfy the rollout threshold. Pass ``binge_aware=False`` to
        reproduce the legacy episode-row independent-sample path.
        """
        domain = self.domains.get_domain(domain_id)
        if domain is None:
            raise DomainValidationError(f"Cannot issue docket for unknown domain '{domain_id}'")

        ts = int(now_ts if now_ts is not None else time.time())
        overlap_audit = self.audience.audit_domain_overlaps(domain_id)
        schedule_conflicted = experiment_id in overlap_audit.conflicted_experiment_ids

        use_binge = (
            bool(self.policy.get("binge_aware_gate", True))
            if binge_aware is None
            else bool(binge_aware)
        )
        binge_report = None
        if use_binge:
            # M8 path: one deterministic pass over all stored rows feeds chain
            # segmentation, viewer-cluster aggregation, dual-track SRM and cluster mSPRT.
            binge_report = self.binge.analyze_from_store(
                experiment_id=experiment_id,
                launch_ts=launch_ts,
                eval_end_ts=eval_end_ts,
            )
            # The breaker only ever sees the authoritative viewer-unit SRM result,
            # so ACTIVITY_DEPTH_SHIFT (row noise from binge depth) cannot trip it.
            srm_result = binge_report.probe.traffic_srm
            seq_verdict = binge_report.verdict
            srm_status_for_decision = binge_report.probe.status_code
            sampling_unit = "viewer_cluster_capped"
        else:
            srm_result = self.probe.probe_from_watch_events(
                experiment_id=experiment_id,
                start_ts=launch_ts,
                end_ts=eval_end_ts,
            )
            seq_verdict = self.evaluator.evaluate_experiment(
                experiment_id=experiment_id,
                launch_ts=launch_ts,
                eval_end_ts=eval_end_ts,
            )
            srm_status_for_decision = srm_result.status_code
            sampling_unit = "episode_row_independent"

        breaker = self.killswitch.evaluate_and_enforce(
            domain_id=domain_id,
            srm_result=srm_result,
            seq_verdict=seq_verdict,
            now_ts=ts,
        )

        decision, rationale = decide_rollout_action(
            schedule_conflicted=schedule_conflicted,
            killswitch_tripped=breaker.state.tripped,
            srm_status=srm_status_for_decision,
            eval_verdict=seq_verdict.verdict,
        )

        # Verify downstream routing reflects the updated killswitch/domain state immediately.
        post_routes: list[dict[str, Any]] = []
        if sample_viewers:
            probe_ts = max(launch_ts, min(eval_end_ts - 1, launch_ts + 60))
            for viewer in sample_viewers:
                req = RoutingRequest(
                    session_id=f"docket_probe_{viewer.viewer_id}",
                    domain_id=domain_id,
                    viewer=viewer,
                    event_ts=probe_ts,
                )
                post_routes.append(self.router.route_session(req, use_cache=True).to_dict())

        docket_id = f"dk_{domain_id}_{experiment_id}_v{domain.lock_version}_k{breaker.state.lock_version}"
        audit_trail = {
            "rationale": rationale,
            "domain_digest": domain.config_digest,
            "schedule_conflicted": schedule_conflicted,
            "overlap_count": len(overlap_audit.overlaps),
            "sampling_unit": sampling_unit,
            "srm_status": srm_status_for_decision,
            "srm_chi_square": round(srm_result.chi_square, 6),
            "srm_p_value": round(srm_result.p_value, 8),
            "cuped_effect": round(seq_verdict.cuped_effect, 6),
            "bounce_lift": round(seq_verdict.bounce_lift, 6),
            "always_valid_p": round(seq_verdict.always_valid_p, 8),
            "killswitch_tripped": breaker.state.tripped,
            "killswitch_reason": breaker.state.reason_code,
            "blocked_variants": list(breaker.state.blocked_variants),
            "invalidated_cache_rows": breaker.invalidated_cache_rows,
            "breach_details": list(breaker.breach_details),
            # M8 deterministic binge/簇证据摘要，参与 SHA-256 回执，重跑业务结果可验。
            "binge_guard": binge_report.audit_summary() if binge_report is not None else None,
        }

        docket = build_rollout_docket(
            docket_id=docket_id,
            domain_id=domain_id,
            experiment_id=experiment_id,
            decision=decision,
            domain_version=domain.lock_version,
            killswitch_version=breaker.state.lock_version,
            srm_status=srm_status_for_decision,
            eval_verdict=seq_verdict.verdict,
            audit_trail=audit_trail,
            created_at=ts,
        )
        self.store.save_rollout_docket(docket.to_dict())
        self.store.record_propagation(
            source_module="rollout_docket",
            target_module="audit_ledger",
            domain_id=domain_id,
            from_version=domain.lock_version,
            to_version=breaker.state.lock_version,
            event_kind="DOCKET_ISSUED",
            detail={
                "docket_id": docket.docket_id,
                "decision": docket.decision,
                "receipt_hash": docket.receipt_hash,
            },
            now_ts=ts,
        )

        verification = verify_docket_receipt(docket)
        trail = self.list_propagation_trail(domain_id=domain_id)
        return RolloutGateReport(
            docket=docket,
            verification=verification,
            propagation_trail=trail,
            post_gate_sample_routes=post_routes,
            binge_report=binge_report.to_dict() if binge_report is not None else None,
        )

    def list_dockets(self, domain_id: str | None = None) -> list[RolloutDocket]:
        return [RolloutDocket.from_store_row(r) for r in self.store.list_rollout_dockets(domain_id)]

    def verify_stored_docket(self, docket_id: str) -> DocketVerification | None:
        for docket in self.list_dockets():
            if docket.docket_id == docket_id:
                return verify_docket_receipt(docket)
        return None

    def list_propagation_trail(self, domain_id: str | None = None) -> list[PropagationRecord]:
        rows = self.store.list_propagations(domain_id=domain_id)
        return [PropagationRecord.from_store_row(r) for r in rows]
