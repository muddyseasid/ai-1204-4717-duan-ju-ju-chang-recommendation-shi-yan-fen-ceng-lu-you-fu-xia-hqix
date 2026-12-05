"""Service facade for the binge-chain aware sampling guard (M8).

The service is stateless with respect to analysis: it loads WatchRecord lists (or SQLite
watch logs), runs the deterministic chain -> cluster -> dual-track probe -> cluster
mSPRT pipeline, and returns a :class:`BingeGateReport` carrying a SHA-256 business
fingerprint. Re-running the same batch (even with shuffled/reversed input order) yields
identical probe, confidence band, and business key.
"""

from __future__ import annotations

import hashlib
import json
from typing import Any, Iterable, Sequence

from ..core.gate_store import GateStore, load_policy_config
from ..sequential_eval.contracts import EvalConfig, WatchRecord
from ..sequential_eval.msprt_estimator import extract_pit_baseline, evaluate_sequential_guardrail
from .chain_builder import build_binge_chains, event_sort_key
from .cluster_aggregator import aggregate_arm_profiles, build_cluster_verdict
from .contracts import BingeGateReport, BingeGuardConfig
from .depth_srm import evaluate_depth_aware_probe


def canonical_json(payload: Any) -> str:
    """Deterministic JSON encoding with sorted keys and no whitespace variance."""
    return json.dumps(
        payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str
    )


def digest_records(records: Sequence[WatchRecord]) -> str:
    """Stable content digest of the exact batch independent of input ordering."""
    canonical = [
        {
            "event_id": r.event_id,
            "viewer_id": r.viewer_id,
            "experiment_id": r.experiment_id,
            "variant": r.variant,
            "drama_id": r.drama_id,
            "episode_no": int(r.episode_no),
            "event_ts": int(r.event_ts),
            "watch_seconds": float(r.watch_seconds),
            "duration_seconds": float(r.duration_seconds),
            "bounced": int(r.bounced),
            "paid_cents": int(r.paid_cents),
        }
        for r in sorted(records, key=event_sort_key)
    ]
    return hashlib.sha256(canonical_json(canonical).encode("utf-8")).hexdigest()[:32]


class BingeGuardService:
    """Runs the binge-aware SRM decomposition and viewer-cluster sequential guardrail."""

    def __init__(
        self,
        store: GateStore | None = None,
        policy: dict[str, Any] | None = None,
        config: BingeGuardConfig | None = None,
    ) -> None:
        self.store = store
        self.policy = policy if policy is not None else load_policy_config()
        self.config = config or BingeGuardConfig.from_policy(self.policy)

    # ------------------------------------------------------------------ resolution
    def _resolve_treatment(
        self,
        experiment_id: str,
        records: Sequence[WatchRecord],
        cfg: BingeGuardConfig,
        explicit: str | None = None,
    ) -> str:
        if explicit:
            return explicit
        if self.store is not None:
            sched = self.store.get_schedule(experiment_id)
            if sched is not None:
                non_control = [
                    v for v in sorted(sched["treatment_weights"]) if v != cfg.control_variant
                ]
                if non_control:
                    return non_control[0]
        observed = sorted({r.variant for r in records if r.variant != cfg.control_variant})
        return observed[0] if observed else "treatment"

    def _resolve_weights(
        self,
        experiment_id: str,
        records: Sequence[WatchRecord],
        explicit: dict[str, float] | None = None,
    ) -> dict[str, float]:
        if explicit:
            return {str(k): float(v) for k, v in explicit.items()}
        if self.store is not None:
            sched = self.store.get_schedule(experiment_id)
            if sched is not None and sched.get("treatment_weights"):
                return {str(k): float(v) for k, v in sched["treatment_weights"].items()}
        variants = sorted({r.variant for r in records})
        if not variants:
            return {self.config.control_variant: 1.0}
        equal = 1.0 / float(len(variants))
        return {v: equal for v in variants}

    # ------------------------------------------------------------------ core entry
    def analyze_records(
        self,
        experiment_id: str,
        records: Iterable[WatchRecord],
        *,
        launch_ts: int,
        eval_end_ts: int,
        treatment_variant: str | None = None,
        expected_weights: dict[str, float] | None = None,
        include_naive_contrast: bool = True,
    ) -> BingeGateReport:
        """Run the full binge-aware pipeline on an in-memory WatchRecord batch."""
        cfg = self.config
        # Canonicalize the whole batch up front so every downstream accumulation
        # (PIT baseline Welford, per-viewer means, legacy contrast, mSPRT moments)
        # runs in one fixed order regardless of the caller's list ordering. This
        # makes reruns bit-for-bit identical, not just verdict-identical.
        all_records = sorted(records, key=event_sort_key)
        treatment = self._resolve_treatment(experiment_id, all_records, cfg, treatment_variant)
        weights = self._resolve_weights(experiment_id, all_records, expected_weights)

        in_window = [
            r for r in all_records if int(launch_ts) <= int(r.event_ts) < int(eval_end_ts)
        ]

        chains = build_binge_chains(in_window, chain_gap_seconds=cfg.chain_gap_seconds)
        # PIT baseline strictly uses event_ts < launch_ts across the whole batch (TRAP-42).
        baseline = extract_pit_baseline(all_records, launch_ts=int(launch_ts))
        aggregation = aggregate_arm_profiles(in_window, chains, cfg, baseline)
        probe = evaluate_depth_aware_probe(
            experiment_id=experiment_id,
            records=in_window,
            expected_weights=weights,
            treatment_variant=treatment,
            control_variant=cfg.control_variant,
            config=cfg,
        )
        verdict = build_cluster_verdict(
            experiment_id=experiment_id,
            launch_ts=int(launch_ts),
            eval_end_ts=int(eval_end_ts),
            treatment_variant=treatment,
            config=cfg,
            aggregation=aggregation,
            baseline=baseline,
        )

        naive_verdict = None
        if include_naive_contrast:
            naive_cfg = EvalConfig(
                alpha=cfg.alpha,
                tau_sq=cfg.tau_sq,
                min_samples_per_arm=int(self.policy.get("min_sequential_samples_per_arm", 10)),
                control_variant=cfg.control_variant,
                max_bounce_lift=cfg.max_bounce_lift,
            )
            naive_verdict = evaluate_sequential_guardrail(
                experiment_id=experiment_id,
                records=all_records,
                launch_ts=int(launch_ts),
                eval_end_ts=int(eval_end_ts),
                treatment_variant=treatment,
                config=naive_cfg,
            )

        input_digest = digest_records(all_records)
        business_key = self._build_business_key(probe=probe, verdict=verdict, aggregation=aggregation, chains=chains)
        fingerprint = hashlib.sha256(
            canonical_json({"input_digest": input_digest, "business_key": business_key}).encode("utf-8")
        ).hexdigest()[:32]

        diagnostics = list(probe.diagnostics) + list(verdict.diagnostics)
        return BingeGateReport(
            experiment_id=experiment_id,
            launch_ts=int(launch_ts),
            eval_end_ts=int(eval_end_ts),
            treatment_variant=treatment,
            control_variant=cfg.control_variant,
            config=cfg,
            chains=chains,
            arms=aggregation.arms,
            probe=probe,
            verdict=verdict,
            input_digest=input_digest,
            fingerprint=fingerprint,
            business_key=business_key,
            naive_verdict=naive_verdict,
            cross_variant_viewers=aggregation.cross_variant_viewers,
            diagnostics=diagnostics,
        )

    def analyze_from_store(
        self,
        experiment_id: str,
        *,
        launch_ts: int,
        eval_end_ts: int,
        treatment_variant: str | None = None,
        expected_weights: dict[str, float] | None = None,
        include_naive_contrast: bool = True,
    ) -> BingeGateReport:
        """Load all watch rows for an experiment from SQLite and run the pipeline."""
        if self.store is None:
            raise RuntimeError("BingeGuardService.analyze_from_store requires a GateStore")
        rows = self.store.query_watch_events(experiment_id=experiment_id)
        records = [WatchRecord.from_dict(row) for row in rows]
        return self.analyze_records(
            experiment_id,
            records,
            launch_ts=launch_ts,
            eval_end_ts=eval_end_ts,
            treatment_variant=treatment_variant,
            expected_weights=expected_weights,
            include_naive_contrast=include_naive_contrast,
        )

    def analyze_payload(self, payload: dict[str, Any]) -> BingeGateReport:
        """HTTP/CLI adapter: accept ``watch_events`` or ``records`` raw dicts."""
        raw_events = payload.get("watch_events")
        if raw_events is None:
            raw_events = payload.get("records") or []
        records = [WatchRecord.from_dict(dict(raw)) for raw in raw_events]
        return self.analyze_records(
            str(payload["experiment_id"]),
            records,
            launch_ts=int(payload["launch_ts"]),
            eval_end_ts=int(payload["eval_end_ts"]),
            treatment_variant=payload.get("treatment_variant"),
            expected_weights=payload.get("expected_weights"),
            include_naive_contrast=bool(payload.get("include_naive_contrast", True)),
        )

    # ------------------------------------------------------------- determinism key
    @staticmethod
    def _build_business_key(probe: Any, verdict: Any, aggregation: Any, chains: Any) -> dict[str, Any]:
        return {
            "probe_status": probe.status_code,
            "srm_alert": bool(probe.srm_alert),
            "traffic_srm": {
                "status": probe.traffic_srm.status_code,
                "chi_square": float(probe.traffic_srm.chi_square),
                "p_value": float(probe.traffic_srm.p_value),
                "total_viewers": int(probe.traffic_srm.total_exposures),
                "df": int(probe.traffic_srm.degrees_of_freedom),
            },
            "record_srm": {
                "status": probe.record_srm.status_code,
                "chi_square": float(probe.record_srm.chi_square),
                "p_value": float(probe.record_srm.p_value),
                "total_rows": int(probe.record_srm.total_exposures),
            },
            "activity_depth_shift": bool(probe.activity_shift.shift_detected),
            "depth_ratio": float(probe.activity_shift.depth_ratio),
            "sequential": {
                "verdict": verdict.verdict,
                "cuped_effect": float(verdict.cuped_effect),
                "raw_effect": float(verdict.raw_effect),
                "always_valid_p": float(verdict.always_valid_p),
                "e_value": float(verdict.e_value),
                "ci_low": float(verdict.ci_low),
                "ci_high": float(verdict.ci_high),
                "bounce_lift": float(verdict.bounce_lift),
                "combined_variance": float(verdict.combined_variance),
                "theta": float(verdict.cuped_theta),
            },
            "arms": {
                variant: {
                    "viewer_count": profile.viewer_count,
                    "episode_count": profile.episode_count,
                    "chain_count": profile.chain_count,
                    "capped_weight": profile.total_weight,
                    "effective_sample_size": float(profile.effective_sample_size),
                    "heavy_viewer_count": profile.heavy_viewer_count,
                    "capped_bounce_rate": float(profile.capped_bounce_rate),
                    "cuped_weighted_mean": float(profile.cuped_completion_weighted),
                    "cluster_variance_of_mean": float(profile.cluster_variance_of_mean),
                }
                for variant, profile in sorted(aggregation.arms.items())
            },
            "chain_count": len(chains),
        }
