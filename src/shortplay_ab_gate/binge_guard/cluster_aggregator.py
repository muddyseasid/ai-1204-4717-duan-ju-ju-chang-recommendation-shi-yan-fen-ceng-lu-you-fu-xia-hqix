"""Viewer-cluster aggregation and cluster-robust always-valid sequential evaluation.

Why this middle ground exists:
- Per-viewer averaging treats every viewer as one sample and erases the depth signal
  of long binge chains (a viewer watching 40 episodes counts exactly like one watching
  1 episode).
- Per-episode counting treats rows as independent, so a handful of heavy viewers with
  hundred-episode tails dominate means, variance, and sample-size gates (pseudo-
  replication).

The estimator keeps depth in the weighting but bounds each cluster's leverage:
``w_v = min(episode_rows_v, binge_episode_cap)``. Inference stays at the viewer unit:
moments are computed across viewer scores and the variance of the capped-weighted mean
uses the cluster design factor ``s_cluster^2 * sum(w^2) / W^2`` (which reduces to the
legacy ``s^2 / n`` when every viewer contributes a single episode). The mSPRT
always-valid band is then computed from that combined cluster variance.
"""

from __future__ import annotations

import statistics
from dataclasses import dataclass
from typing import Sequence

from ..sequential_eval.contracts import (
    ArmSequentialStats,
    CUPEDBaselineSummary,
    SequentialVerdict,
    WatchRecord,
    WelfordMoments,
)
from ..sequential_eval.msprt_estimator import (
    WelfordAccumulator,
    compute_cuped_theta,
    compute_msprt_statistics,
    compute_welford_moments,
)
from .chain_builder import chains_by_viewer
from .contracts import BingeArmProfile, BingeChain, BingeGuardConfig, ViewerCluster


@dataclass(frozen=True)
class ArmAggregation:
    arms: dict[str, BingeArmProfile]
    theta: float
    cross_variant_viewers: list[str]


def _empty_moments() -> WelfordMoments:
    return WelfordMoments(count=0, mean=0.0, variance=0.0, std_dev=0.0)


def _viewer_raw_mean(recs: Sequence[WatchRecord]) -> float:
    acc = WelfordAccumulator()
    for rec in recs:
        acc.update(rec.completion_ratio)
    return acc.mean


def aggregate_arm_profiles(
    records: Sequence[WatchRecord],
    chains: Sequence[BingeChain],
    config: BingeGuardConfig,
    baseline: CUPEDBaselineSummary,
) -> ArmAggregation:
    """Build sorted per-arm viewer-cluster profiles with capped depth weights."""
    global_x = baseline.baseline_moments.mean if baseline.covered_viewers > 0 else 0.0
    chain_index = chains_by_viewer(chains)

    # Group in-window records by variant -> viewer (sorted keys for determinism).
    grouped: dict[str, dict[str, list[WatchRecord]]] = {}
    viewer_variants: dict[str, set[str]] = {}
    for rec in records:
        grouped.setdefault(rec.variant, {}).setdefault(rec.viewer_id, []).append(rec)
        viewer_variants.setdefault(rec.viewer_id, set()).add(rec.variant)

    # Viewer-level CUPED theta is estimated from cluster pairs (Y_v, X_v), never from
    # episode rows, so heavy viewers cannot multiply the covariate sample.
    theta_y: list[float] = []
    theta_x: list[float] = []
    raw_means: dict[tuple[str, str], float] = {}
    for variant in sorted(grouped):
        for viewer_id in sorted(grouped[variant]):
            recs = grouped[variant][viewer_id]
            y_mean = _viewer_raw_mean(recs)
            raw_means[(variant, viewer_id)] = y_mean
            theta_y.append(y_mean)
            theta_x.append(baseline.viewer_baselines.get(viewer_id, global_x))
    theta = compute_cuped_theta(theta_y, theta_x) if theta_y else 0.0

    cross_variant = sorted(v for v, variants in viewer_variants.items() if len(variants) > 1)

    arms: dict[str, BingeArmProfile] = {}
    for variant in sorted(grouped):
        viewer_clusters: list[ViewerCluster] = []
        arm_chains = [c for c in chains if c.variant == variant]
        total_bounces = 0
        total_paid_cents = 0
        paid_viewer_count = 0
        episode_counts: list[int] = []

        for viewer_id in sorted(grouped[variant]):
            recs = sorted(
                grouped[variant][viewer_id],
                key=lambda r: (int(r.episode_no), int(r.event_ts), r.event_id),
            )
            n_rows = len(recs)
            episode_counts.append(n_rows)
            completion_mean = raw_means[(variant, viewer_id)]
            bounce_count = sum(int(r.bounced > 0) for r in recs)
            bounce_rate = bounce_count / float(n_rows) if n_rows > 0 else 0.0
            paid_cents = sum(int(r.paid_cents) for r in recs)
            paid = paid_cents > 0
            if paid:
                paid_viewer_count += 1
            total_bounces += bounce_count
            total_paid_cents += paid_cents

            x_cov = baseline.viewer_baselines.get(viewer_id, global_x)
            cuped_score = completion_mean - theta * (x_cov - global_x)
            weight = max(1, min(n_rows, config.max_episodes_per_viewer))
            viewer_chains = chain_index.get(viewer_id, [])
            viewer_clusters.append(
                ViewerCluster(
                    viewer_id=viewer_id,
                    variant=variant,
                    episode_count=n_rows,
                    chain_count=len(viewer_chains),
                    max_chain_events=max((c.event_count for c in viewer_chains), default=0),
                    max_chain_span=max((c.episode_span for c in viewer_chains), default=0),
                    completion_mean=completion_mean,
                    cuped_score=cuped_score,
                    bounce_count=bounce_count,
                    bounce_rate=bounce_rate,
                    paid_cents=paid_cents,
                    paid=paid,
                    weight=weight,
                    is_heavy=n_rows > config.heavy_viewer_episodes,
                    baseline_covariate=x_cov,
                    event_ids=tuple(r.event_id for r in sorted(
                        recs, key=lambda r: r.event_id
                    )),
                )
            )

        viewer_count = len(viewer_clusters)
        episode_count = sum(episode_counts)
        weights = [vc.weight for vc in viewer_clusters]
        weight_sum = sum(weights)
        weight_sq_sum = sum(w * w for w in weights)
        ess = (weight_sum * weight_sum / weight_sq_sum) if weight_sq_sum > 0 else 0.0

        weighted_raw = (
            sum(vc.weight * vc.completion_mean for vc in viewer_clusters) / weight_sum
            if weight_sum > 0 else 0.0
        )
        weighted_cuped = (
            sum(vc.weight * vc.cuped_score for vc in viewer_clusters) / weight_sum
            if weight_sum > 0 else 0.0
        )
        capped_bounce = (
            sum(vc.weight * vc.bounce_rate for vc in viewer_clusters) / weight_sum
            if weight_sum > 0 else 0.0
        )

        score_moments = compute_welford_moments([vc.cuped_score for vc in viewer_clusters])
        cluster_var_mean = (
            score_moments.variance * weight_sq_sum / (weight_sum * weight_sum)
            if weight_sum > 0 else 0.0
        )

        top_rows = max(episode_counts) if episode_counts else 0
        top_weight = max(weights) if weights else 0
        median_depth = statistics.median(episode_counts) if episode_counts else 0.0

        arms[variant] = BingeArmProfile(
            variant=variant,
            viewer_count=viewer_count,
            episode_count=episode_count,
            chain_count=len(arm_chains),
            total_weight=weight_sum,
            effective_sample_size=ess,
            heavy_viewer_count=sum(1 for vc in viewer_clusters if vc.is_heavy),
            max_viewer_episodes=top_rows,
            top_viewer_episode_share=(top_rows / float(episode_count)) if episode_count else 0.0,
            top_viewer_weight_share=(top_weight / float(weight_sum)) if weight_sum else 0.0,
            episodes_per_viewer=(episode_count / float(viewer_count)) if viewer_count else 0.0,
            median_episodes_per_viewer=float(median_depth),
            episode_bounce_rate=(total_bounces / float(episode_count)) if episode_count else 0.0,
            capped_bounce_rate=capped_bounce,
            raw_completion_weighted=weighted_raw,
            cuped_completion_weighted=weighted_cuped,
            cluster_score_mean=score_moments.mean,
            cluster_score_variance=score_moments.variance,
            cluster_variance_of_mean=cluster_var_mean,
            paid_viewers=paid_viewer_count,
            paid_cents=total_paid_cents,
            chains=sorted(arm_chains, key=lambda c: (c.viewer_id, c.drama_id, c.start_episode)),
            viewers=viewer_clusters,
        )

    return ArmAggregation(arms=arms, theta=theta, cross_variant_viewers=cross_variant)


def _arm_stats_from_profile(variant: str, profile: BingeArmProfile | None) -> ArmSequentialStats:
    if profile is None or profile.viewer_count == 0:
        return ArmSequentialStats(
            variant=variant,
            sample_count=0,
            raw_completion=_empty_moments(),
            cuped_completion=_empty_moments(),
            bounce_rate=0.0,
        )
    raw_moments = compute_welford_moments([v.completion_mean for v in profile.viewers])
    cuped_moments = compute_welford_moments([v.cuped_score for v in profile.viewers])
    return ArmSequentialStats(
        variant=variant,
        sample_count=profile.viewer_count,
        raw_completion=raw_moments,
        cuped_completion=cuped_moments,
        bounce_rate=profile.capped_bounce_rate,
    )


def build_cluster_verdict(
    *,
    experiment_id: str,
    launch_ts: int,
    eval_end_ts: int,
    treatment_variant: str,
    config: BingeGuardConfig,
    aggregation: ArmAggregation,
    baseline: CUPEDBaselineSummary,
) -> SequentialVerdict:
    """Construct the cluster-aware mSPRT verdict with the always-valid confidence band."""
    arms = aggregation.arms
    ctrl_profile = arms.get(config.control_variant)
    treat_profile = arms.get(treatment_variant)
    ctrl_stats = _arm_stats_from_profile(config.control_variant, ctrl_profile)
    treat_stats = _arm_stats_from_profile(treatment_variant, treat_profile)

    raw_effect = (
        treat_profile.raw_completion_weighted - ctrl_profile.raw_completion_weighted
        if ctrl_profile and treat_profile else 0.0
    )
    cuped_effect = (
        treat_profile.cuped_completion_weighted - ctrl_profile.cuped_completion_weighted
        if ctrl_profile and treat_profile else 0.0
    )
    bounce_lift = (
        treat_profile.capped_bounce_rate - ctrl_profile.capped_bounce_rate
        if ctrl_profile and treat_profile else 0.0
    )

    diagnostics: list[str] = [
        "[binge_guard] cluster unit=viewer; weights=min(episodes, cap="
        f"{config.max_episodes_per_viewer}); "
        f"control viewers={ctrl_stats.sample_count} rows={ctrl_profile.episode_count if ctrl_profile else 0}; "
        f"treatment viewers={treat_stats.sample_count} rows={treat_profile.episode_count if treat_profile else 0}"
    ]

    if (
        ctrl_stats.sample_count < config.min_viewers_per_arm
        or treat_stats.sample_count < config.min_viewers_per_arm
    ):
        diagnostics.append(
            f"Viewer-cluster sample insufficient per arm: control={ctrl_stats.sample_count}, "
            f"treatment={treat_stats.sample_count}, required_viewers="
            f"{config.min_viewers_per_arm} (episode rows cannot satisfy the rollout threshold)"
        )
        return SequentialVerdict(
            experiment_id=experiment_id,
            control_variant=config.control_variant,
            treatment_variant=treatment_variant,
            launch_ts=launch_ts,
            eval_end_ts=eval_end_ts,
            cuped_theta=aggregation.theta,
            raw_effect=raw_effect,
            cuped_effect=cuped_effect,
            bounce_lift=bounce_lift,
            combined_variance=0.0,
            e_value=1.0,
            always_valid_p=1.0,
            ci_low=cuped_effect,
            ci_high=cuped_effect,
            verdict="INSUFFICIENT_DATA",
            baseline=baseline,
            control_stats=ctrl_stats,
            treatment_stats=treat_stats,
            diagnostics=diagnostics,
        )

    combined_var = (
        (ctrl_profile.cluster_variance_of_mean if ctrl_profile else 0.0)
        + (treat_profile.cluster_variance_of_mean if treat_profile else 0.0)
    )
    e_value, av_p, ci_low, ci_high = compute_msprt_statistics(
        effect=cuped_effect,
        combined_variance=combined_var,
        tau_sq=config.tau_sq,
        alpha=config.alpha,
    )

    if av_p < config.alpha and (cuped_effect < 0.0 or bounce_lift >= config.max_bounce_lift):
        verdict = "DEGRADED_STOP"
        diagnostics.append(
            f"Cluster always-valid degradation: cuped_effect={cuped_effect:.4f}, "
            f"bounce_lift={bounce_lift:.4f}, p_av={av_p:.6g} < {config.alpha}"
        )
    elif av_p < config.alpha and cuped_effect > 0.0 and bounce_lift < config.max_bounce_lift:
        verdict = "POSITIVE_SHIP"
        diagnostics.append(
            f"Cluster always-valid positive lift confirmed across viewer clusters: "
            f"cuped_effect={cuped_effect:.4f}, p_av={av_p:.6g}"
        )
    else:
        verdict = "INCONCLUSIVE_CONTINUE"
        diagnostics.append(
            f"Cluster sequential boundary not crossed: cuped_effect={cuped_effect:.4f}, "
            f"p_av={av_p:.6g}, CI=[{ci_low:.4f},{ci_high:.4f}]"
        )

    if aggregation.cross_variant_viewers:
        diagnostics.append(
            f"Same viewer_id observed under multiple variants: {aggregation.cross_variant_viewers}"
        )

    return SequentialVerdict(
        experiment_id=experiment_id,
        control_variant=config.control_variant,
        treatment_variant=treatment_variant,
        launch_ts=launch_ts,
        eval_end_ts=eval_end_ts,
        cuped_theta=aggregation.theta,
        raw_effect=raw_effect,
        cuped_effect=cuped_effect,
        bounce_lift=bounce_lift,
        combined_variance=combined_var,
        e_value=e_value,
        always_valid_p=av_p,
        ci_low=ci_low,
        ci_high=ci_high,
        verdict=verdict,
        baseline=baseline,
        control_stats=ctrl_stats,
        treatment_stats=treat_stats,
        diagnostics=diagnostics,
    )
