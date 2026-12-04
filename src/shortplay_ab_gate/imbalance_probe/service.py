"""Service facade for probing SRM and safe slice metrics from observations or SQLite watch logs."""

from __future__ import annotations

from ..core.gate_store import GateStore, load_policy_config
from ..salt_router.contracts import RoutingOutcome
from .contracts import BucketObservation, SRMProbeResult
from .srm_detector import evaluate_srm_probe


class ImbalanceProbeService:
    """Reconciles live watch/routing logs against expected traffic weights to detect SRM."""

    def __init__(self, store: GateStore, policy: dict[str, object] | None = None) -> None:
        self.store = store
        self.policy = policy if policy is not None else load_policy_config()
        self.srm_alpha = float(self.policy.get("srm_alpha", 0.001))  # type: ignore[arg-type]
        self.min_srm_exposures = int(self.policy.get("min_srm_exposures", 20))  # type: ignore[arg-type]

    def probe_observations(
        self,
        experiment_id: str,
        observations: list[BucketObservation],
        expected_weights: dict[str, float],
        *,
        alpha: float | None = None,
        min_exposures: int | None = None,
    ) -> SRMProbeResult:
        """Probe explicit bucket observations against expected traffic weights."""
        return evaluate_srm_probe(
            experiment_id=experiment_id,
            observations=observations,
            expected_weights=expected_weights,
            alpha=self.srm_alpha if alpha is None else alpha,
            min_exposures=self.min_srm_exposures if min_exposures is None else min_exposures,
        )

    def probe_routing_outcomes(
        self,
        experiment_id: str,
        outcomes: list[RoutingOutcome],
        expected_weights: dict[str, float],
    ) -> SRMProbeResult:
        """Aggregate RoutingOutcome records into bucket counts and execute SRM probe."""
        counts: dict[str, int] = {variant: 0 for variant in expected_weights}
        for outcome in outcomes:
            if outcome.experiment_id == experiment_id:
                counts[outcome.variant] = counts.get(outcome.variant, 0) + 1
        observations = [
            BucketObservation(variant=v, exposures=c) for v, c in sorted(counts.items())
        ]
        return self.probe_observations(
            experiment_id=experiment_id,
            observations=observations,
            expected_weights=expected_weights,
        )

    def probe_from_watch_events(
        self,
        experiment_id: str,
        *,
        start_ts: int,
        end_ts: int,
        expected_weights: dict[str, float] | None = None,
        completion_ratio_threshold: float = 0.75,
    ) -> SRMProbeResult:
        """Aggregate in-window [start_ts, end_ts) watch events from SQLite and probe SRM."""
        weights = expected_weights
        if weights is None:
            sched = self.store.get_schedule(experiment_id)
            weights = dict(sched["treatment_weights"]) if sched is not None else {}

        events = self.store.query_watch_events(
            experiment_id=experiment_id,
            start_ts=start_ts,
            end_ts=end_ts,
        )
        by_variant: dict[str, dict[str, int]] = {
            v: {"exposures": 0, "bounces": 0, "completions": 0, "paid_users": 0, "paid_cents": 0}
            for v in weights
        }
        paid_viewers_by_variant: dict[str, set[str]] = {v: set() for v in weights}

        for ev in events:
            variant = str(ev["variant"])
            bucket = by_variant.setdefault(
                variant,
                {"exposures": 0, "bounces": 0, "completions": 0, "paid_users": 0, "paid_cents": 0},
            )
            bucket["exposures"] += 1
            bucket["bounces"] += 1 if int(ev["bounced"]) > 0 else 0
            dur = float(ev["duration_seconds"])
            watch = float(ev["watch_seconds"])
            if dur > 0.0 and (watch / dur) >= completion_ratio_threshold:
                bucket["completions"] += 1
            paid_cents = int(ev["paid_cents"])
            if paid_cents > 0:
                bucket["paid_cents"] += paid_cents
                paid_viewers_by_variant.setdefault(variant, set()).add(str(ev["viewer_id"]))

        observations: list[BucketObservation] = []
        for variant, stats in sorted(by_variant.items()):
            observations.append(
                BucketObservation(
                    variant=variant,
                    exposures=stats["exposures"],
                    bounces=stats["bounces"],
                    completions=stats["completions"],
                    paid_users=len(paid_viewers_by_variant.get(variant, set())),
                    paid_cents=stats["paid_cents"],
                )
            )

        return self.probe_observations(
            experiment_id=experiment_id,
            observations=observations,
            expected_weights=weights,
        )
