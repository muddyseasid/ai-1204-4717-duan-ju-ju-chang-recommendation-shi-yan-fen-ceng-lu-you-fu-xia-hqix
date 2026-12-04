"""Service facade for ingesting watch logs and running PIT mSPRT sequential evaluations."""

from __future__ import annotations

from typing import Any

from ..core.gate_store import GateStore, load_policy_config
from .contracts import (
    CUPEDBaselineSummary,
    EvalConfig,
    SequentialVerdict,
    WatchRecord,
    WelfordMoments,
)
from .msprt_estimator import (
    compute_welford_moments,
    evaluate_sequential_guardrail,
    extract_pit_baseline,
)


class SequentialEvalService:
    """Evaluates short-drama recommendation experiments via PIT CUPED and mSPRT."""

    def __init__(self, store: GateStore, policy: dict[str, object] | None = None) -> None:
        self.store = store
        self.policy = policy if policy is not None else load_policy_config()
        self.default_config = EvalConfig(
            alpha=float(self.policy.get("sequential_alpha", 0.05)),  # type: ignore[arg-type]
            tau_sq=float(self.policy.get("msprt_tau_sq", 0.015)),  # type: ignore[arg-type]
            min_samples_per_arm=int(self.policy.get("min_sequential_samples_per_arm", 10)),  # type: ignore[arg-type]
            control_variant=str(self.policy.get("fallback_variant", "control")),
            max_bounce_lift=float(self.policy.get("max_bounce_lift", 0.05)),  # type: ignore[arg-type]
        )

    def ingest_watch_logs(self, raw_events: list[dict[str, Any]]) -> int:
        """Persist timestamped pre-experiment and in-experiment watch logs into SQLite."""
        return self.store.ingest_watch_events(raw_events)

    def compute_moments(self, values: list[float]) -> WelfordMoments:
        """Expose numerically stable Welford single-pass moments computation."""
        return compute_welford_moments(values)

    def inspect_pit_baseline(self, experiment_id: str, launch_ts: int) -> CUPEDBaselineSummary:
        """Extract Point-in-Time pre-launch baseline directly from stored SQLite events."""
        rows = self.store.query_watch_events(experiment_id=experiment_id)
        records = [WatchRecord.from_dict(r) for r in rows]
        return extract_pit_baseline(records, launch_ts=launch_ts)

    def evaluate_experiment(
        self,
        experiment_id: str,
        *,
        launch_ts: int,
        eval_end_ts: int,
        treatment_variant: str | None = None,
        config: EvalConfig | None = None,
    ) -> SequentialVerdict:
        """Load watch events from SQLite and execute PIT CUPED + mSPRT evaluation."""
        cfg = config or self.default_config
        rows = self.store.query_watch_events(experiment_id=experiment_id)
        records = [WatchRecord.from_dict(r) for r in rows]

        chosen_treatment = treatment_variant
        if chosen_treatment is None:
            sched = self.store.get_schedule(experiment_id)
            if sched is not None:
                non_control = [
                    v for v in sorted(sched["treatment_weights"]) if v != cfg.control_variant
                ]
                if non_control:
                    chosen_treatment = non_control[0]
        if chosen_treatment is None:
            observed_non_control = sorted(
                {r.variant for r in records if r.variant != cfg.control_variant}
            )
            chosen_treatment = observed_non_control[0] if observed_non_control else "treatment"

        return evaluate_sequential_guardrail(
            experiment_id=experiment_id,
            records=records,
            launch_ts=launch_ts,
            eval_end_ts=eval_end_ts,
            treatment_variant=chosen_treatment,
            config=cfg,
        )

    def evaluate_records(
        self,
        experiment_id: str,
        records: list[WatchRecord],
        *,
        launch_ts: int,
        eval_end_ts: int,
        treatment_variant: str,
        config: EvalConfig | None = None,
    ) -> SequentialVerdict:
        """Run in-memory PIT CUPED + mSPRT evaluation directly on WatchRecord list."""
        return evaluate_sequential_guardrail(
            experiment_id=experiment_id,
            records=records,
            launch_ts=launch_ts,
            eval_end_ts=eval_end_ts,
            treatment_variant=treatment_variant,
            config=config or self.default_config,
        )
