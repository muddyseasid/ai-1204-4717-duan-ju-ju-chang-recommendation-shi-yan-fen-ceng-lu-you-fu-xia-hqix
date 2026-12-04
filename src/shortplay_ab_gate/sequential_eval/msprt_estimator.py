"""Welford single-pass moments, Point-in-Time CUPED extraction, and mSPRT sequential engine."""

from __future__ import annotations

import math

from .contracts import (
    ArmSequentialStats,
    CUPEDBaselineSummary,
    EvalConfig,
    SequentialVerdict,
    WatchRecord,
    WelfordMoments,
)


class WelfordAccumulator:
    """Single-pass online mean and variance accumulator immune to offset cancellation (TRAP-32)."""

    def __init__(self) -> None:
        self.count: int = 0
        self.mean: float = 0.0
        self.m2: float = 0.0

    def update(self, value: float) -> None:
        if not math.isfinite(value):
            return
        self.count += 1
        delta = value - self.mean
        self.mean += delta / self.count
        delta2 = value - self.mean
        self.m2 += delta * delta2

    def update_many(self, values: list[float]) -> None:
        for val in values:
            self.update(val)

    @property
    def sample_variance(self) -> float:
        if self.count < 2:
            return 0.0
        return max(0.0, self.m2 / float(self.count - 1))

    @property
    def population_variance(self) -> float:
        if self.count < 1:
            return 0.0
        return max(0.0, self.m2 / float(self.count))

    def to_moments(self) -> WelfordMoments:
        var = self.sample_variance
        return WelfordMoments(
            count=self.count,
            mean=self.mean,
            variance=var,
            std_dev=math.sqrt(var) if var > 0.0 else 0.0,
        )


def compute_welford_moments(values: list[float]) -> WelfordMoments:
    """Compute numerically stable Welford moments for a sequence (TRAP-32)."""
    acc = WelfordAccumulator()
    acc.update_many(values)
    return acc.to_moments()


def compute_cuped_theta(outcomes: list[float], covariates: list[float]) -> float:
    """Compute CUPED linear adjustment coefficient Cov(Y, X) / Var(X) using online co-moments."""
    if len(outcomes) != len(covariates) or len(outcomes) < 2:
        return 0.0
    n = 0
    mean_x = 0.0
    mean_y = 0.0
    m2_x = 0.0
    c_xy = 0.0
    for y_val, x_val in zip(outcomes, covariates):
        if not (math.isfinite(y_val) and math.isfinite(x_val)):
            continue
        n += 1
        dx = x_val - mean_x
        mean_x += dx / n
        dy = y_val - mean_y
        mean_y += dy / n
        dx2 = x_val - mean_x
        m2_x += dx * dx2
        c_xy += dx * (y_val - mean_y)

    # Constant covariate sequence has m2_x == 0 -> return 0.0 safely without division by zero.
    if n < 2 or m2_x <= 1e-15:
        return 0.0
    theta = c_xy / m2_x
    if not math.isfinite(theta):
        return 0.0
    return max(-2.0, min(2.0, theta))


def extract_pit_baseline(
    records: list[WatchRecord],
    launch_ts: int,
) -> CUPEDBaselineSummary:
    """Extract viewer baseline completion covariates strictly before launch_ts (TRAP-42)."""
    per_viewer: dict[str, WelfordAccumulator] = {}
    pre_events = 0
    for rec in records:
        # Strict inequality ensures post-launch records can never leak into pre-launch baseline.
        if rec.event_ts >= launch_ts:
            continue
        pre_events += 1
        acc = per_viewer.setdefault(rec.viewer_id, WelfordAccumulator())
        acc.update(rec.completion_ratio)

    viewer_baselines: dict[str, float] = {}
    overall = WelfordAccumulator()
    for viewer_id in sorted(per_viewer):
        v_mean = per_viewer[viewer_id].mean
        viewer_baselines[viewer_id] = v_mean
        overall.update(v_mean)

    return CUPEDBaselineSummary(
        launch_ts=launch_ts,
        pre_event_count=pre_events,
        covered_viewers=len(viewer_baselines),
        baseline_moments=overall.to_moments(),
        viewer_baselines=viewer_baselines,
    )


def compute_msprt_statistics(
    effect: float,
    combined_variance: float,
    tau_sq: float,
    alpha: float,
) -> tuple[float, float, float, float]:
    """Compute mSPRT e-value, always-valid p-value, and always-valid confidence interval."""
    safe_tau = max(1e-9, float(tau_sq))
    safe_alpha = max(1e-12, min(0.5, float(alpha)))

    if combined_variance <= 1e-12:
        if abs(effect) <= 1e-12:
            return 1.0, 1.0, effect, effect
        eff_var = 1e-6
    else:
        eff_var = combined_variance

    ratio = eff_var / (eff_var + safe_tau)
    exponent = (safe_tau * effect * effect) / (2.0 * eff_var * (eff_var + safe_tau))
    # Cap exponent to prevent floating-point overflow while preserving monotonicity.
    capped_exp = min(60.0, max(0.0, exponent))
    e_value = math.sqrt(ratio) * math.exp(capped_exp)
    if not math.isfinite(e_value) or e_value <= 0.0:
        e_value = 1.0
    always_valid_p = min(1.0, max(0.0, 1.0 / e_value))

    log_term = 2.0 * math.log(1.0 / safe_alpha) + math.log((eff_var + safe_tau) / eff_var)
    radius_sq = max(0.0, (eff_var * (eff_var + safe_tau) / safe_tau) * max(0.0, log_term))
    radius = math.sqrt(radius_sq)
    return e_value, always_valid_p, effect - radius, effect + radius


def evaluate_sequential_guardrail(
    experiment_id: str,
    records: list[WatchRecord],
    *,
    launch_ts: int,
    eval_end_ts: int,
    treatment_variant: str,
    config: EvalConfig | None = None,
) -> SequentialVerdict:
    """Run PIT CUPED + Welford + mSPRT guardrail evaluation on timestamped watch logs."""
    cfg = config or EvalConfig()
    baseline = extract_pit_baseline(records, launch_ts=launch_ts)
    global_x_mean = baseline.baseline_moments.mean if baseline.covered_viewers > 0 else 0.0

    # Strictly filter in-experiment window using half-open [launch_ts, eval_end_ts).
    in_window = [r for r in records if launch_ts <= r.event_ts < eval_end_ts]
    ctrl_recs = [r for r in in_window if r.variant == cfg.control_variant]
    treat_recs = [r for r in in_window if r.variant == treatment_variant]

    # Build paired (Y, X) vectors for pooled CUPED theta estimation.
    all_y: list[float] = []
    all_x: list[float] = []
    for rec in ctrl_recs + treat_recs:
        all_y.append(rec.completion_ratio)
        all_x.append(baseline.viewer_baselines.get(rec.viewer_id, global_x_mean))
    theta = compute_cuped_theta(all_y, all_x)

    def _summarize_arm(variant_name: str, arm_records: list[WatchRecord]) -> ArmSequentialStats:
        raw_acc = WelfordAccumulator()
        cuped_acc = WelfordAccumulator()
        bounce_count = 0
        for rec in arm_records:
            y_val = rec.completion_ratio
            x_val = baseline.viewer_baselines.get(rec.viewer_id, global_x_mean)
            y_adj = y_val - theta * (x_val - global_x_mean)
            raw_acc.update(y_val)
            cuped_acc.update(y_adj)
            if rec.bounced > 0:
                bounce_count += 1
        bounce_rate = (bounce_count / float(len(arm_records))) if arm_records else 0.0
        return ArmSequentialStats(
            variant=variant_name,
            sample_count=len(arm_records),
            raw_completion=raw_acc.to_moments(),
            cuped_completion=cuped_acc.to_moments(),
            bounce_rate=bounce_rate,
        )

    ctrl_stats = _summarize_arm(cfg.control_variant, ctrl_recs)
    treat_stats = _summarize_arm(treatment_variant, treat_recs)

    raw_effect = treat_stats.raw_completion.mean - ctrl_stats.raw_completion.mean
    cuped_effect = treat_stats.cuped_completion.mean - ctrl_stats.cuped_completion.mean
    bounce_lift = treat_stats.bounce_rate - ctrl_stats.bounce_rate

    diagnostics: list[str] = []
    if (
        ctrl_stats.sample_count < cfg.min_samples_per_arm
        or treat_stats.sample_count < cfg.min_samples_per_arm
    ):
        diagnostics.append(
            f"Insufficient samples per arm: control={ctrl_stats.sample_count}, "
            f"treatment={treat_stats.sample_count}, required={cfg.min_samples_per_arm}"
        )
        return SequentialVerdict(
            experiment_id=experiment_id,
            control_variant=cfg.control_variant,
            treatment_variant=treatment_variant,
            launch_ts=launch_ts,
            eval_end_ts=eval_end_ts,
            cuped_theta=theta,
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
        ctrl_stats.cuped_completion.variance / float(ctrl_stats.sample_count)
        + treat_stats.cuped_completion.variance / float(treat_stats.sample_count)
    )
    e_value, av_p, ci_low, ci_high = compute_msprt_statistics(
        effect=cuped_effect,
        combined_variance=combined_var,
        tau_sq=cfg.tau_sq,
        alpha=cfg.alpha,
    )

    if av_p < cfg.alpha and (cuped_effect < 0.0 or bounce_lift >= cfg.max_bounce_lift):
        verdict = "DEGRADED_STOP"
        diagnostics.append(
            f"Always-valid degradation detected: cuped_effect={cuped_effect:.4f}, "
            f"bounce_lift={bounce_lift:.4f}, p_av={av_p:.6g} < {cfg.alpha}"
        )
    elif av_p < cfg.alpha and cuped_effect > 0.0 and bounce_lift < cfg.max_bounce_lift:
        verdict = "POSITIVE_SHIP"
        diagnostics.append(
            f"Always-valid positive lift confirmed: cuped_effect={cuped_effect:.4f}, "
            f"p_av={av_p:.6g} < {cfg.alpha}"
        )
    else:
        verdict = "INCONCLUSIVE_CONTINUE"
        diagnostics.append(
            f"Sequential boundary not crossed yet: cuped_effect={cuped_effect:.4f}, "
            f"p_av={av_p:.6g}"
        )

    return SequentialVerdict(
        experiment_id=experiment_id,
        control_variant=cfg.control_variant,
        treatment_variant=treatment_variant,
        launch_ts=launch_ts,
        eval_end_ts=eval_end_ts,
        cuped_theta=theta,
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
