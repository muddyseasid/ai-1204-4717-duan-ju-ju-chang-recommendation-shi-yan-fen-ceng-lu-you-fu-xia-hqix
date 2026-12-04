"""Public data contracts for deterministic salted experiment routing."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from ..audience_filter.contracts import ExperimentSchedule, ViewerProfile


@dataclass(frozen=True)
class RoutingRequest:
    """Single short-drama theater session routing request."""

    session_id: str
    domain_id: str
    viewer: ViewerProfile
    event_ts: int

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "RoutingRequest":
        viewer_raw = raw.get("viewer")
        if isinstance(viewer_raw, dict):
            viewer = ViewerProfile.from_dict(viewer_raw)
        else:
            viewer = ViewerProfile.from_dict(raw)
        return cls(
            session_id=str(raw.get("session_id") or f"sess_{viewer.viewer_id}_{raw['event_ts']}"),
            domain_id=str(raw["domain_id"]).strip(),
            viewer=viewer,
            event_ts=int(raw["event_ts"]),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "session_id": self.session_id,
            "domain_id": self.domain_id,
            "viewer": self.viewer.to_dict(),
            "event_ts": self.event_ts,
        }


@dataclass(frozen=True)
class RoutingContext:
    """Immutable snapshot of domain, schedule, and killswitch parameters for pure routing."""

    domain_id: str
    domain_salt: str
    domain_digest: str
    domain_version: int
    schedule: ExperimentSchedule | None
    salt_digest: str
    killswitch_tripped: bool
    killswitch_version: int
    blocked_variants: tuple[str, ...]
    fallback_variant: str = "control"
    total_slots: int = 10000


@dataclass(frozen=True)
class RoutingOutcome:
    """Deterministic routing assignment and cache/killswitch audit metadata."""

    session_id: str
    viewer_id: str
    domain_id: str
    experiment_id: str
    variant: str
    raw_variant: str
    bucket_slot: int
    domain_digest: str
    salt_digest: str
    killswitch_version: int
    cache_status: str
    fallback_reason: str = ""
    rejected_schedules: dict[str, str] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "session_id": self.session_id,
            "viewer_id": self.viewer_id,
            "domain_id": self.domain_id,
            "experiment_id": self.experiment_id,
            "variant": self.variant,
            "raw_variant": self.raw_variant,
            "bucket_slot": self.bucket_slot,
            "domain_digest": self.domain_digest,
            "salt_digest": self.salt_digest,
            "killswitch_version": self.killswitch_version,
            "cache_status": self.cache_status,
            "fallback_reason": self.fallback_reason,
            "rejected_schedules": dict(self.rejected_schedules),
        }


@dataclass(frozen=True)
class BatchRoutingReport:
    """Aggregate summary of a batch routing call."""

    total_requests: int
    variant_counts: dict[str, int]
    cache_status_counts: dict[str, int]
    outcomes: list[RoutingOutcome]

    def to_dict(self) -> dict[str, Any]:
        return {
            "total_requests": self.total_requests,
            "variant_counts": dict(self.variant_counts),
            "cache_status_counts": dict(self.cache_status_counts),
            "outcomes": [o.to_dict() for o in self.outcomes],
        }
