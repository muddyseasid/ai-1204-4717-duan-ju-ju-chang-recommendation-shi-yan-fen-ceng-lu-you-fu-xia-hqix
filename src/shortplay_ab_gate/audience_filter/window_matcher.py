"""Half-open [start, end) window matcher, pairwise overlap detector, and audience rule engine."""

from __future__ import annotations

from .contracts import (
    ExperimentSchedule,
    OverlapConflict,
    ScheduleValidationError,
    ViewerProfile,
)


def validate_schedule(
    schedule: ExperimentSchedule,
    allowed_tiers: set[str] | None = None,
    allowed_cohorts: set[str] | None = None,
) -> None:
    """Validate half-open interval ordering, treatment weights, and targeting vocabularies."""
    if not schedule.experiment_id:
        raise ScheduleValidationError("experiment_id must not be empty")
    if not schedule.domain_id:
        raise ScheduleValidationError(f"schedule '{schedule.experiment_id}' missing domain_id")
    if not schedule.salt:
        raise ScheduleValidationError(f"schedule '{schedule.experiment_id}' requires non-empty salt")
    if schedule.start_ts >= schedule.end_ts:
        raise ScheduleValidationError(
            f"Half-open window [{schedule.start_ts}, {schedule.end_ts}) requires start_ts < end_ts"
        )
    if not schedule.treatment_weights:
        raise ScheduleValidationError(
            f"schedule '{schedule.experiment_id}' must declare at least one variant weight"
        )
    if "control" not in schedule.treatment_weights:
        raise ScheduleValidationError(
            f"schedule '{schedule.experiment_id}' must include a 'control' variant for fallback"
        )
    weight_sum = 0.0
    for variant, weight in schedule.treatment_weights.items():
        if not variant.strip():
            raise ScheduleValidationError("Variant name must not be empty")
        if weight < 0.0:
            raise ScheduleValidationError(
                f"Variant '{variant}' weight {weight} must be non-negative"
            )
        weight_sum += weight
    if abs(weight_sum - 1.0) > 1e-6:
        raise ScheduleValidationError(
            f"schedule '{schedule.experiment_id}' weights sum to {weight_sum:.6f}, expected 1.0"
        )
    if not schedule.target_tiers:
        raise ScheduleValidationError(f"schedule '{schedule.experiment_id}' target_tiers is empty")
    if not schedule.target_cohorts:
        raise ScheduleValidationError(f"schedule '{schedule.experiment_id}' target_cohorts is empty")

    if allowed_tiers:
        unknown_tiers = [t for t in schedule.target_tiers if t not in allowed_tiers]
        if unknown_tiers:
            raise ScheduleValidationError(
                f"schedule '{schedule.experiment_id}' has unsupported tiers: {unknown_tiers}"
            )
    if allowed_cohorts:
        unknown_cohorts = [c for c in schedule.target_cohorts if c not in allowed_cohorts]
        if unknown_cohorts:
            raise ScheduleValidationError(
                f"schedule '{schedule.experiment_id}' has unsupported cohorts: {unknown_cohorts}"
            )


def is_in_half_open_window(event_ts: int, start_ts: int, end_ts: int) -> bool:
    """Return True iff event_ts lies in the half-open interval [start_ts, end_ts) (TRAP-23)."""
    return start_ts <= event_ts < end_ts


def intervals_overlap(start_a: int, end_a: int, start_b: int, end_b: int) -> tuple[bool, int, int]:
    """Check strict overlap of two half-open intervals [start_a, end_a) and [start_b, end_b).

    Adjacent intervals where end_a == start_b or end_b == start_a do NOT overlap.
    """
    overlap_start = max(start_a, start_b)
    overlap_end = min(end_a, end_b)
    return overlap_start < overlap_end, overlap_start, overlap_end


def detect_schedule_overlaps(schedules: list[ExperimentSchedule]) -> list[OverlapConflict]:
    """Detect all pairwise overlapping schedule intervals inside each mutually exclusive domain (TRAP-25)."""
    by_domain: dict[str, list[ExperimentSchedule]] = {}
    for sched in schedules:
        if sched.status.upper() == "ARCHIVED":
            continue
        by_domain.setdefault(sched.domain_id, []).append(sched)

    conflicts: list[OverlapConflict] = []
    for domain_id, items in sorted(by_domain.items()):
        ordered = sorted(items, key=lambda s: (s.start_ts, s.end_ts, s.experiment_id))
        count = len(ordered)
        for idx in range(count):
            left = ordered[idx]
            for jdx in range(idx + 1, count):
                right = ordered[jdx]
                if right.start_ts >= left.end_ts:
                    break
                has_ov, ov_start, ov_end = intervals_overlap(
                    left.start_ts, left.end_ts, right.start_ts, right.end_ts
                )
                if has_ov:
                    conflicts.append(
                        OverlapConflict(
                            domain_id=domain_id,
                            experiment_a=left.experiment_id,
                            experiment_b=right.experiment_id,
                            overlap_start_ts=ov_start,
                            overlap_end_ts=ov_end,
                            overlap_seconds=ov_end - ov_start,
                        )
                    )
    return conflicts


def evaluate_viewer_eligibility(
    viewer: ViewerProfile,
    schedule: ExperimentSchedule,
    event_ts: int,
) -> tuple[bool, str]:
    """Check whether a viewer at event_ts qualifies for the given schedule."""
    if schedule.conflict_flag or schedule.status.upper() == "CONFLICT_BLOCKED":
        return False, f"SCHEDULE_OVERLAP_CONFLICT:{schedule.conflict_reason or 'overlap'}"
    if schedule.status.upper() != "ACTIVE":
        return False, f"SCHEDULE_INACTIVE:{schedule.status}"
    if not is_in_half_open_window(event_ts, schedule.start_ts, schedule.end_ts):
        if event_ts < schedule.start_ts:
            return False, "BEFORE_START_WINDOW"
        return False, "AT_OR_AFTER_END_WINDOW"
    if viewer.tier not in schedule.target_tiers:
        return False, f"TIER_MISMATCH:{viewer.tier}"
    if viewer.cohort not in schedule.target_cohorts:
        return False, f"COHORT_MISMATCH:{viewer.cohort}"
    return True, "ELIGIBLE"
