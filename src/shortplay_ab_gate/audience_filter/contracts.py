"""Public data contracts for viewer eligibility and experiment schedule windows."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


class ScheduleValidationError(ValueError):
    """Raised when an experiment schedule has invalid interval bounds or targeting rules."""


@dataclass(frozen=True)
class ViewerProfile:
    """Short-drama theater viewer attributes used for experiment audience targeting."""

    viewer_id: str
    tier: str
    cohort: str
    region: str = "cn_all"
    recent_episodes: int = 0

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "ViewerProfile":
        return cls(
            viewer_id=str(raw["viewer_id"]).strip(),
            tier=str(raw.get("tier", "free")).strip(),
            cohort=str(raw.get("cohort", "returning")).strip(),
            region=str(raw.get("region", "cn_all")).strip(),
            recent_episodes=int(raw.get("recent_episodes", 0)),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "viewer_id": self.viewer_id,
            "tier": self.tier,
            "cohort": self.cohort,
            "region": self.region,
            "recent_episodes": self.recent_episodes,
        }


@dataclass(frozen=True)
class ExperimentSchedule:
    """Scheduled experiment bound to a mutually exclusive domain and half-open [start_ts, end_ts)."""

    experiment_id: str
    domain_id: str
    treatment_weights: dict[str, float]
    target_tiers: tuple[str, ...]
    target_cohorts: tuple[str, ...]
    start_ts: int
    end_ts: int
    salt: str
    status: str = "ACTIVE"
    conflict_flag: bool = False
    conflict_reason: str = ""
    lock_version: int = 1

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "ExperimentSchedule":
        weights = {str(k): float(v) for k, v in dict(raw["treatment_weights"]).items()}
        return cls(
            experiment_id=str(raw["experiment_id"]).strip(),
            domain_id=str(raw["domain_id"]).strip(),
            treatment_weights=weights,
            target_tiers=tuple(str(x).strip() for x in raw.get("target_tiers", [])),
            target_cohorts=tuple(str(x).strip() for x in raw.get("target_cohorts", [])),
            start_ts=int(raw["start_ts"]),
            end_ts=int(raw["end_ts"]),
            salt=str(raw["salt"]).strip(),
            status=str(raw.get("status", "ACTIVE")),
            conflict_flag=bool(raw.get("conflict_flag", False)),
            conflict_reason=str(raw.get("conflict_reason", "")),
            lock_version=int(raw.get("lock_version", 1)),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "experiment_id": self.experiment_id,
            "domain_id": self.domain_id,
            "treatment_weights": dict(self.treatment_weights),
            "target_tiers": list(self.target_tiers),
            "target_cohorts": list(self.target_cohorts),
            "start_ts": self.start_ts,
            "end_ts": self.end_ts,
            "salt": self.salt,
            "status": self.status,
            "conflict_flag": self.conflict_flag,
            "conflict_reason": self.conflict_reason,
            "lock_version": self.lock_version,
        }


@dataclass(frozen=True)
class OverlapConflict:
    """Detected schedule interval overlap between two experiments inside one domain."""

    domain_id: str
    experiment_a: str
    experiment_b: str
    overlap_start_ts: int
    overlap_end_ts: int
    overlap_seconds: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "domain_id": self.domain_id,
            "experiment_a": self.experiment_a,
            "experiment_b": self.experiment_b,
            "overlap_start_ts": self.overlap_start_ts,
            "overlap_end_ts": self.overlap_end_ts,
            "overlap_seconds": self.overlap_seconds,
        }


@dataclass(frozen=True)
class FilterDecision:
    """Outcome of matching a viewer and timestamp against a domain's experiment schedules."""

    viewer_id: str
    domain_id: str
    event_ts: int
    eligible_experiments: list[ExperimentSchedule]
    rejected_reasons: dict[str, str] = field(default_factory=dict)
    killswitch_tripped: bool = False
    blocked_variants: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "viewer_id": self.viewer_id,
            "domain_id": self.domain_id,
            "event_ts": self.event_ts,
            "eligible_experiment_ids": [e.experiment_id for e in self.eligible_experiments],
            "rejected_reasons": dict(self.rejected_reasons),
            "killswitch_tripped": self.killswitch_tripped,
            "blocked_variants": list(self.blocked_variants),
        }


@dataclass(frozen=True)
class ScheduleAuditSummary:
    """Summary of schedule registration and pairwise overlap audit for a domain."""

    domain_id: str
    total_schedules: int
    active_non_conflicting: int
    conflicted_experiment_ids: list[str]
    overlaps: list[OverlapConflict]

    def to_dict(self) -> dict[str, Any]:
        return {
            "domain_id": self.domain_id,
            "total_schedules": self.total_schedules,
            "active_non_conflicting": self.active_non_conflicting,
            "conflicted_experiment_ids": list(self.conflicted_experiment_ids),
            "overlaps": [ov.to_dict() for ov in self.overlaps],
        }
