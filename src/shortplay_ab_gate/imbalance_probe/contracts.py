"""Public data contracts for SRM probing and zero-safe slice health metrics."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class BucketObservation:
    """Aggregated theater exposure and outcome counts for a single experiment variant."""

    variant: str
    exposures: int
    bounces: int = 0
    completions: int = 0
    paid_users: int = 0
    paid_cents: int = 0

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "BucketObservation":
        return cls(
            variant=str(raw["variant"]).strip(),
            exposures=int(raw.get("exposures", 0)),
            bounces=int(raw.get("bounces", 0)),
            completions=int(raw.get("completions", 0)),
            paid_users=int(raw.get("paid_users", 0)),
            paid_cents=int(raw.get("paid_cents", 0)),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "variant": self.variant,
            "exposures": self.exposures,
            "bounces": self.bounces,
            "completions": self.completions,
            "paid_users": self.paid_users,
            "paid_cents": self.paid_cents,
        }


@dataclass(frozen=True)
class SliceHealthMetric:
    """Zero-safe conversion, bounce, completion, and ARPPU metrics for one variant slice."""

    variant: str
    exposures: int
    expected_share: float
    observed_share: float
    bounce_rate: float
    completion_rate: float
    pay_conversion_rate: float
    arppu_cents: float
    slice_status: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "variant": self.variant,
            "exposures": self.exposures,
            "expected_share": round(self.expected_share, 6),
            "observed_share": round(self.observed_share, 6),
            "bounce_rate": round(self.bounce_rate, 6),
            "completion_rate": round(self.completion_rate, 6),
            "pay_conversion_rate": round(self.pay_conversion_rate, 6),
            "arppu_cents": round(self.arppu_cents, 4),
            "slice_status": self.slice_status,
        }


@dataclass(frozen=True)
class SRMProbeResult:
    """Complete output of chi-square Sample Ratio Mismatch and slice health diagnostics."""

    experiment_id: str
    total_exposures: int
    chi_square: float
    degrees_of_freedom: int
    p_value: float
    alpha: float
    srm_alert: bool
    status_code: str
    slices: list[SliceHealthMetric] = field(default_factory=list)
    diagnostics: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "experiment_id": self.experiment_id,
            "total_exposures": self.total_exposures,
            "chi_square": round(self.chi_square, 6),
            "degrees_of_freedom": self.degrees_of_freedom,
            "p_value": round(self.p_value, 8),
            "alpha": self.alpha,
            "srm_alert": self.srm_alert,
            "status_code": self.status_code,
            "slices": [s.to_dict() for s in self.slices],
            "diagnostics": list(self.diagnostics),
        }
