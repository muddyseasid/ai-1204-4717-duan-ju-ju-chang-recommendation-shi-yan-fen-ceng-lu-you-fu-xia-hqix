"""Dual-track SRM: viewer-unit traffic probe (authoritative) vs episode-row diagnostic.

The router hashes ``viewer_id`` to a bucket, so the true Sample Ratio Mismatch test
must count *distinct randomized viewers* per arm. Counting watch-event rows instead
turns the strategy-driven lift in episodes per viewer (activity depth) into a fake
ratio mismatch and can falsely trip the breaker. The row-level chi-square is retained
only as a diagnostic; when it alerts while the viewer-unit probe is healthy and the
treatment arm's episodes-per-viewer has shifted beyond the configured ratio, the
result is classified ``ACTIVITY_DEPTH_SHIFT`` and never raises ``srm_alert``.
"""

from __future__ import annotations

from collections import defaultdict
from typing import Sequence

from ..imbalance_probe.contracts import BucketObservation, SRMProbeResult
from ..imbalance_probe.srm_detector import evaluate_srm_probe
from ..sequential_eval.contracts import WatchRecord
from .contracts import (
    ACTIVITY_DEPTH_SHIFT,
    BingeAwareProbeResult,
    BingeGuardConfig,
    ActivityDepthShift,
    DepthArmStat,
)


def _completion_ratio(rec: WatchRecord, threshold: float) -> bool:
    return rec.completion_ratio >= threshold


def row_level_bucket_observations(
    records: Sequence[WatchRecord],
    variants: Sequence[str],
    completion_threshold: float = 0.75,
) -> list[BucketObservation]:
    """Aggregate raw watch-event rows exactly like the legacy watch-log SRM path."""
    stats: dict[str, dict[str, int]] = {
        v: {"exposures": 0, "bounces": 0, "completions": 0, "paid_users": 0, "paid_cents": 0}
        for v in variants
    }
    paid_viewers: dict[str, set[str]] = {v: set() for v in variants}
    for rec in records:
        bucket = stats.setdefault(
            rec.variant,
            {"exposures": 0, "bounces": 0, "completions": 0, "paid_users": 0, "paid_cents": 0},
        )
        bucket["exposures"] += 1
        bucket["bounces"] += int(rec.bounced > 0)
        if _completion_ratio(rec, completion_threshold):
            bucket["completions"] += 1
        if rec.paid_cents > 0:
            bucket["paid_cents"] += int(rec.paid_cents)
            paid_viewers.setdefault(rec.variant, set()).add(rec.viewer_id)
    return [
        BucketObservation(
            variant=v,
            exposures=stats[v]["exposures"],
            bounces=stats[v]["bounces"],
            completions=stats[v]["completions"],
            paid_users=len(paid_viewers.get(v, set())),
            paid_cents=stats[v]["paid_cents"],
        )
        for v in sorted(stats)
    ]


def viewer_level_bucket_observations(
    records: Sequence[WatchRecord],
    variants: Sequence[str],
    completion_threshold: float = 0.75,
) -> list[BucketObservation]:
    """Aggregate one observation per distinct randomized viewer (the SRM unit).

    Outcome counts are also expressed in viewer units: a viewer counts as bounced if
    any episode bounced, as completed if their mean episode completion clears the
    threshold, and as paid if any paid event exists.
    """
    per_viewer: dict[tuple[str, str], list[WatchRecord]] = defaultdict(list)
    for rec in records:
        per_viewer[(rec.variant, rec.viewer_id)].append(rec)

    arms: dict[str, dict[str, object]] = {
        v: {"viewers": set(), "bounced_viewers": set(), "completed_viewers": set(),
            "paid_viewers": set(), "paid_cents": 0}
        for v in variants
    }
    for (variant, viewer_id), recs in per_viewer.items():
        arm = arms.setdefault(
            variant,
            {"viewers": set(), "bounced_viewers": set(), "completed_viewers": set(),
             "paid_viewers": set(), "paid_cents": 0},
        )
        arm["viewers"].add(viewer_id)
        if any(int(r.bounced) > 0 for r in recs):
            arm["bounced_viewers"].add(viewer_id)
        mean_completion = sum(r.completion_ratio for r in recs) / float(len(recs))
        if mean_completion >= completion_threshold:
            arm["completed_viewers"].add(viewer_id)
        paid_total = sum(int(r.paid_cents) for r in recs)
        if paid_total > 0:
            arm["paid_viewers"].add(viewer_id)
            arm["paid_cents"] = int(arm["paid_cents"]) + paid_total  # type: ignore[operator]

    observations: list[BucketObservation] = []
    for variant in sorted(arms):
        arm = arms[variant]
        observations.append(
            BucketObservation(
                variant=variant,
                exposures=len(arm["viewers"]),  # type: ignore[arg-type]
                bounces=len(arm["bounced_viewers"]),  # type: ignore[arg-type]
                completions=len(arm["completed_viewers"]),  # type: ignore[arg-type]
                paid_users=len(arm["paid_viewers"]),  # type: ignore[arg-type]
                paid_cents=int(arm["paid_cents"]),
            )
        )
    return observations


def depth_arm_stats(
    records: Sequence[WatchRecord],
    variants: Sequence[str],
    cap: int,
) -> dict[str, DepthArmStat]:
    """Per-arm viewer/row/depth counts used for the activity-shift explanation."""
    viewers: dict[str, set[str]] = {v: set() for v in variants}
    rows: dict[str, int] = {v: 0 for v in variants}
    per_viewer_rows: dict[tuple[str, str], int] = defaultdict(int)
    for rec in records:
        viewers.setdefault(rec.variant, set()).add(rec.viewer_id)
        rows[rec.variant] = rows.get(rec.variant, 0) + 1
        per_viewer_rows[(rec.variant, rec.viewer_id)] += 1

    stats: dict[str, DepthArmStat] = {}
    for variant in sorted(set(variants) | set(rows)):
        vcount = len(viewers.get(variant, set()))
        rcount = rows.get(variant, 0)
        capped_weight = sum(
            min(count, cap)
            for (v, _viewer), count in per_viewer_rows.items()
            if v == variant
        )
        stats[variant] = DepthArmStat(
            variant=variant,
            viewer_count=vcount,
            episode_count=rcount,
            episodes_per_viewer=(rcount / float(vcount)) if vcount > 0 else 0.0,
            capped_weight=capped_weight,
        )
    return stats


def evaluate_depth_aware_probe(
    experiment_id: str,
    records: Sequence[WatchRecord],
    expected_weights: dict[str, float],
    *,
    treatment_variant: str,
    control_variant: str,
    config: BingeGuardConfig,
) -> BingeAwareProbeResult:
    """Run the authoritative viewer-unit SRM and the diagnostic row-unit SRM."""
    variants = sorted(expected_weights.keys())
    traffic_obs = viewer_level_bucket_observations(
        records, variants, completion_threshold=config.completion_threshold
    )
    record_obs = row_level_bucket_observations(
        records, variants, completion_threshold=config.completion_threshold
    )

    traffic_srm: SRMProbeResult = evaluate_srm_probe(
        experiment_id=experiment_id,
        observations=traffic_obs,
        expected_weights=expected_weights,
        alpha=config.srm_alpha,
        min_exposures=config.min_srm_viewers_total,
    )
    record_srm: SRMProbeResult = evaluate_srm_probe(
        experiment_id=experiment_id,
        observations=record_obs,
        expected_weights=expected_weights,
        alpha=config.srm_alpha,
        min_exposures=config.min_srm_record_rows,
    )

    depth_stats = depth_arm_stats(records, variants, config.max_episodes_per_viewer)
    ctrl_depth = depth_stats.get(control_variant)
    treat_depth = depth_stats.get(treatment_variant)
    ctrl_rpv = ctrl_depth.episodes_per_viewer if ctrl_depth else 0.0
    treat_rpv = treat_depth.episodes_per_viewer if treat_depth else 0.0
    depth_ratio = (treat_rpv / ctrl_rpv) if ctrl_rpv > 0.0 else 0.0

    # The dangerous false-positive: row-level chi-square screams SRM while the
    # randomized viewer counts are balanced and the treatment simply has deeper binge.
    shift_detected = (
        bool(record_srm.srm_alert)
        and not bool(traffic_srm.srm_alert)
        and depth_ratio >= config.depth_shift_ratio
        and traffic_srm.status_code in ("HEALTHY", "ZERO_PAY_SLICE")
    )

    gap = float(record_srm.chi_square - traffic_srm.chi_square)
    if shift_detected:
        explanation = (
            f"Viewer-unit SRM healthy (chi2={traffic_srm.chi_square:.4f}, "
            f"p={traffic_srm.p_value:.6g}) but episode-row SRM alerts "
            f"(chi2={record_srm.chi_square:.4f}, p={record_srm.p_value:.6g}); "
            f"treatment depth {treat_rpv:.2f} eps/viewer vs control {ctrl_rpv:.2f} "
            f"(ratio={depth_ratio:.2f} >= {config.depth_shift_ratio}); the row "
            "imbalance is activity increment from binge chains, not traffic mismatch."
        )
        status_code = ACTIVITY_DEPTH_SHIFT
    else:
        explanation = (
            "Authoritative viewer-unit split drives the SRM verdict; episode-row "
            "track is retained only as depth diagnostics."
        )
        status_code = traffic_srm.status_code

    activity = ActivityDepthShift(
        shift_detected=shift_detected,
        depth_ratio=depth_ratio,
        ratio_threshold=config.depth_shift_ratio,
        traffic_record_chi2_gap=gap,
        arms=[depth_stats[v] for v in sorted(depth_stats)],
        explanation=explanation,
    )

    diagnostics: list[str] = list(traffic_srm.diagnostics)
    diagnostics.append(
        f"[binge_guard] sampling unit=viewer_cluster; traffic chi2="
        f"{traffic_srm.chi_square:.4f} p={traffic_srm.p_value:.6g}; "
        f"row chi2={record_srm.chi_square:.4f} p={record_srm.p_value:.6g}; "
        f"depth_ratio={depth_ratio:.4f}"
    )
    if shift_detected:
        diagnostics.append(f"[binge_guard] classified {ACTIVITY_DEPTH_SHIFT}: no SRM breaker trip")
    if record_srm.srm_alert and not shift_detected and not traffic_srm.srm_alert:
        diagnostics.append(
            "[binge_guard] row-level SRM alert without qualifying depth shift; "
            "authoritative viewer verdict remains the gate signal"
        )

    return BingeAwareProbeResult(
        experiment_id=experiment_id,
        status_code=status_code,
        srm_alert=bool(traffic_srm.srm_alert),
        sampling_unit="viewer_cluster",
        traffic_srm=traffic_srm,
        record_srm=record_srm,
        activity_shift=activity,
        diagnostics=diagnostics,
    )
