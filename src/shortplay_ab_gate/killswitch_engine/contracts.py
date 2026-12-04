"""Public data contracts for negative guardrail evaluation and persisted killswitch state."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class GuardrailThresholds:
    """Negative metric stop-loss thresholds for short-drama recommendation experiments."""

    max_bounce_lift: float = 0.05
    hard_bounce_ceiling: float = 0.48
    max_completion_drop: float = -0.06
    srm_alpha: float = 0.001
    fallback_variant: str = "control"

    @classmethod
    def from_policy(cls, policy: dict[str, Any]) -> "GuardrailThresholds":
        return cls(
            max_bounce_lift=float(policy.get("max_bounce_lift", 0.05)),
            hard_bounce_ceiling=float(policy.get("hard_bounce_ceiling", 0.48)),
            max_completion_drop=float(policy.get("max_completion_drop", -0.06)),
            srm_alpha=float(policy.get("srm_alpha", 0.001)),
            fallback_variant=str(policy.get("fallback_variant", "control")),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "max_bounce_lift": self.max_bounce_lift,
            "hard_bounce_ceiling": self.hard_bounce_ceiling,
            "max_completion_drop": self.max_completion_drop,
            "srm_alpha": self.srm_alpha,
            "fallback_variant": self.fallback_variant,
        }


@dataclass(frozen=True)
class KillswitchState:
    """Persisted killswitch record for an experiment domain."""

    domain_id: str
    tripped: bool
    blocked_variants: tuple[str, ...]
    reason_code: str
    trigger_metric: str
    observed_value: float
    threshold_value: float
    lock_version: int
    tripped_at: int
    operator: str

    @classmethod
    def from_store_row(cls, row: dict[str, Any]) -> "KillswitchState":
        return cls(
            domain_id=str(row["domain_id"]),
            tripped=bool(row["tripped"]),
            blocked_variants=tuple(str(v) for v in row.get("blocked_variants", [])),
            reason_code=str(row.get("reason_code", "NONE")),
            trigger_metric=str(row.get("trigger_metric", "")),
            observed_value=float(row.get("observed_value", 0.0)),
            threshold_value=float(row.get("threshold_value", 0.0)),
            lock_version=int(row.get("lock_version", 0)),
            tripped_at=int(row.get("tripped_at", 0)),
            operator=str(row.get("operator", "none")),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "domain_id": self.domain_id,
            "tripped": self.tripped,
            "blocked_variants": list(self.blocked_variants),
            "reason_code": self.reason_code,
            "trigger_metric": self.trigger_metric,
            "observed_value": round(self.observed_value, 6),
            "threshold_value": round(self.threshold_value, 6),
            "lock_version": self.lock_version,
            "tripped_at": self.tripped_at,
            "operator": self.operator,
        }


@dataclass(frozen=True)
class BreakerDecision:
    """Outcome of guardrail circuit-breaker evaluation and state propagation."""

    domain_id: str
    should_trip: bool
    reason_code: str
    trigger_metric: str
    observed_value: float
    threshold_value: float
    blocked_variants: tuple[str, ...]
    state: KillswitchState
    invalidated_cache_rows: int = 0
    breach_details: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "domain_id": self.domain_id,
            "should_trip": self.should_trip,
            "reason_code": self.reason_code,
            "trigger_metric": self.trigger_metric,
            "observed_value": round(self.observed_value, 6),
            "threshold_value": round(self.threshold_value, 6),
            "blocked_variants": list(self.blocked_variants),
            "state": self.state.to_dict(),
            "invalidated_cache_rows": self.invalidated_cache_rows,
            "breach_details": list(self.breach_details),
        }
