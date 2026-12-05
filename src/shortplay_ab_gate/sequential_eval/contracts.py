"""Public data contracts for PIT sequential significance evaluation."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class WatchRecord:
    """Timestamped short-drama watch log record used for PIT baseline and outcome computation."""

    event_id: str
    viewer_id: str
    experiment_id: str
    variant: str
    event_ts: int
    watch_seconds: float
    duration_seconds: float
    bounced: int = 0
    paid_cents: int = 0
    drama_id: str = "unknown_drama"
    episode_no: int = 1

    @property
    def completion_ratio(self) -> float:
        if self.duration_seconds <= 0.0:
            return 0.0
        ratio = self.watch_seconds / self.duration_seconds
        return max(0.0, min(1.0, ratio))

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "WatchRecord":
        return cls(
            event_id=str(raw["event_id"]),
            viewer_id=str(raw["viewer_id"]),
            experiment_id=str(raw["experiment_id"]),
            variant=str(raw["variant"]),
            event_ts=int(raw["event_ts"]),
            watch_seconds=float(raw["watch_seconds"]),
            duration_seconds=float(raw["duration_seconds"]),
            bounced=int(raw.get("bounced", 0)),
            paid_cents=int(raw.get("paid_cents", 0)),
            drama_id=str(raw.get("drama_id", "unknown_drama")),
            episode_no=int(raw.get("episode_no", 1)),
        )


@dataclass(frozen=True)
class EvalConfig:
    """Statistical hyperparameters for always-valid mSPRT sequential guardrails."""

    alpha: float = 0.05
    tau_sq: float = 0.015
    min_samples_per_arm: int = 10
    control_variant: str = "control"
    max_bounce_lift: float = 0.05

    def to_dict(self) -> dict[str, Any]:
        return {
            "alpha": self.alpha,
            "tau_sq": self.tau_sq,
            "min_samples_per_arm": self.min_samples_per_arm,
            "control_variant": self.control_variant,
            "max_bounce_lift": self.max_bounce_lift,
        }


@dataclass(frozen=True)
class WelfordMoments:
    """Single-pass numerically stable mean and sample variance moments."""

    count: int
    mean: float
    variance: float
    std_dev: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "count": self.count,
            "mean": round(self.mean, 8),
            "variance": round(self.variance, 8),
            "std_dev": round(self.std_dev, 8),
        }


@dataclass(frozen=True)
class CUPEDBaselineSummary:
    """Point-in-Time pre-experiment baseline covariate summary (strictly event_ts < launch_ts)."""

    launch_ts: int
    pre_event_count: int
    covered_viewers: int
    baseline_moments: WelfordMoments
    viewer_baselines: dict[str, float] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "launch_ts": self.launch_ts,
            "pre_event_count": self.pre_event_count,
            "covered_viewers": self.covered_viewers,
            "baseline_moments": self.baseline_moments.to_dict(),
        }


@dataclass(frozen=True)
class ArmSequentialStats:
    """Per-variant outcome and CUPED-adjusted Welford statistics."""

    variant: str
    sample_count: int
    raw_completion: WelfordMoments
    cuped_completion: WelfordMoments
    bounce_rate: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "variant": self.variant,
            "sample_count": self.sample_count,
            "raw_completion": self.raw_completion.to_dict(),
            "cuped_completion": self.cuped_completion.to_dict(),
            "bounce_rate": round(self.bounce_rate, 6),
        }


@dataclass(frozen=True)
class SequentialVerdict:
    """Always-valid mSPRT evaluation verdict comparing treatment against control."""

    experiment_id: str
    control_variant: str
    treatment_variant: str
    launch_ts: int
    eval_end_ts: int
    cuped_theta: float
    raw_effect: float
    cuped_effect: float
    bounce_lift: float
    combined_variance: float
    e_value: float
    always_valid_p: float
    ci_low: float
    ci_high: float
    verdict: str
    baseline: CUPEDBaselineSummary
    control_stats: ArmSequentialStats
    treatment_stats: ArmSequentialStats
    diagnostics: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "experiment_id": self.experiment_id,
            "control_variant": self.control_variant,
            "treatment_variant": self.treatment_variant,
            "launch_ts": self.launch_ts,
            "eval_end_ts": self.eval_end_ts,
            "cuped_theta": round(self.cuped_theta, 6),
            "raw_effect": round(self.raw_effect, 6),
            "cuped_effect": round(self.cuped_effect, 6),
            "bounce_lift": round(self.bounce_lift, 6),
            "combined_variance": round(self.combined_variance, 8),
            "e_value": round(self.e_value, 6),
            "always_valid_p": round(self.always_valid_p, 8),
            "ci_low": round(self.ci_low, 6),
            "ci_high": round(self.ci_high, 6),
            "verdict": self.verdict,
            "baseline": self.baseline.to_dict(),
            "control_stats": self.control_stats.to_dict(),
            "treatment_stats": self.treatment_stats.to_dict(),
            "diagnostics": list(self.diagnostics),
        }
