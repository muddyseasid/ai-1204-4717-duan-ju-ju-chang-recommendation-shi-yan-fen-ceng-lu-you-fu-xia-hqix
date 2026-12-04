"""Service facade for schedule registration, overlap conflict auditing, and viewer filtering."""

from __future__ import annotations

from ..core.gate_store import GateStore, load_policy_config
from .contracts import (
    ExperimentSchedule,
    FilterDecision,
    OverlapConflict,
    ScheduleAuditSummary,
    ScheduleValidationError,
    ViewerProfile,
)
from .window_matcher import (
    detect_schedule_overlaps,
    evaluate_viewer_eligibility,
    validate_schedule,
)


class AudienceFilterService:
    """Persists experiment schedules, audits domain overlaps, and matches viewer sessions."""

    def __init__(self, store: GateStore, policy: dict[str, object] | None = None) -> None:
        self.store = store
        loaded = policy if policy is not None else load_policy_config()
        self.allowed_tiers = set(loaded.get("allowed_tiers", []))  # type: ignore[arg-type]
        self.allowed_cohorts = set(loaded.get("allowed_cohorts", []))  # type: ignore[arg-type]

    def register_schedules(
        self,
        schedules: list[ExperimentSchedule],
        *,
        require_existing_domain: bool = True,
    ) -> dict[str, ScheduleAuditSummary]:
        """Validate and persist schedules, then run pairwise overlap conflict audit per domain."""
        touched_domains: set[str] = set()
        for schedule in schedules:
            validate_schedule(
                schedule,
                allowed_tiers=self.allowed_tiers or None,
                allowed_cohorts=self.allowed_cohorts or None,
            )
            if require_existing_domain and self.store.get_domain_node(schedule.domain_id) is None:
                raise ScheduleValidationError(
                    f"Schedule '{schedule.experiment_id}' references unknown domain '{schedule.domain_id}'"
                )
            self.store.upsert_schedule(
                experiment_id=schedule.experiment_id,
                domain_id=schedule.domain_id,
                treatment_weights=schedule.treatment_weights,
                target_tiers=list(schedule.target_tiers),
                target_cohorts=list(schedule.target_cohorts),
                start_ts=schedule.start_ts,
                end_ts=schedule.end_ts,
                salt=schedule.salt,
                status=schedule.status,
                conflict_flag=False,
                conflict_reason="",
            )
            touched_domains.add(schedule.domain_id)

        summaries: dict[str, ScheduleAuditSummary] = {}
        for domain_id in sorted(touched_domains):
            summaries[domain_id] = self.audit_domain_overlaps(domain_id)
        return summaries

    def audit_domain_overlaps(self, domain_id: str) -> ScheduleAuditSummary:
        """Audit all schedules in a domain for overlapping windows and persist conflict flags."""
        rows = self.store.list_schedules(domain_id=domain_id)
        schedules = [ExperimentSchedule.from_dict(r) for r in rows]
        overlaps: list[OverlapConflict] = detect_schedule_overlaps(schedules)

        reasons_by_exp: dict[str, list[str]] = {}
        for conflict in overlaps:
            msg_a = (
                f"overlaps {conflict.experiment_b} on "
                f"[{conflict.overlap_start_ts},{conflict.overlap_end_ts})"
            )
            msg_b = (
                f"overlaps {conflict.experiment_a} on "
                f"[{conflict.overlap_start_ts},{conflict.overlap_end_ts})"
            )
            reasons_by_exp.setdefault(conflict.experiment_a, []).append(msg_a)
            reasons_by_exp.setdefault(conflict.experiment_b, []).append(msg_b)

        conflicted_ids: list[str] = []
        active_clean = 0
        for sched in schedules:
            if sched.experiment_id in reasons_by_exp:
                reason_text = "; ".join(reasons_by_exp[sched.experiment_id])
                self.store.update_schedule_conflict(
                    sched.experiment_id,
                    conflict_flag=True,
                    conflict_reason=reason_text,
                    status="CONFLICT_BLOCKED",
                )
                conflicted_ids.append(sched.experiment_id)
            else:
                if sched.conflict_flag:
                    self.store.update_schedule_conflict(
                        sched.experiment_id,
                        conflict_flag=False,
                        conflict_reason="",
                        status="ACTIVE",
                    )
                if sched.status.upper() != "ARCHIVED":
                    active_clean += 1

        if conflicted_ids:
            self.store.invalidate_routing_cache(domain_id)
            self.store.record_propagation(
                source_module="audience_filter",
                target_module="salt_router",
                domain_id=domain_id,
                from_version=0,
                to_version=len(conflicted_ids),
                event_kind="SCHEDULE_OVERLAP_MARKED",
                detail={
                    "conflicted_experiments": sorted(conflicted_ids),
                    "overlap_count": len(overlaps),
                },
            )

        return ScheduleAuditSummary(
            domain_id=domain_id,
            total_schedules=len(schedules),
            active_non_conflicting=active_clean,
            conflicted_experiment_ids=sorted(conflicted_ids),
            overlaps=overlaps,
        )

    def match_viewer(
        self,
        viewer: ViewerProfile,
        domain_id: str,
        event_ts: int,
    ) -> FilterDecision:
        """Evaluate all schedules in domain_id for viewer at event_ts, consulting killswitch state."""
        rows = self.store.list_schedules(domain_id=domain_id)
        schedules = [ExperimentSchedule.from_dict(r) for r in rows]
        killswitch = self.store.get_killswitch(domain_id)

        eligible: list[ExperimentSchedule] = []
        rejected: dict[str, str] = {}
        for sched in schedules:
            ok, reason = evaluate_viewer_eligibility(viewer, sched, event_ts)
            if ok:
                eligible.append(sched)
            else:
                rejected[sched.experiment_id] = reason

        return FilterDecision(
            viewer_id=viewer.viewer_id,
            domain_id=domain_id,
            event_ts=event_ts,
            eligible_experiments=eligible,
            rejected_reasons=rejected,
            killswitch_tripped=bool(killswitch["tripped"]),
            blocked_variants=tuple(killswitch["blocked_variants"]),
        )

    def list_domain_schedules(self, domain_id: str | None = None) -> list[ExperimentSchedule]:
        return [ExperimentSchedule.from_dict(r) for r in self.store.list_schedules(domain_id)]
