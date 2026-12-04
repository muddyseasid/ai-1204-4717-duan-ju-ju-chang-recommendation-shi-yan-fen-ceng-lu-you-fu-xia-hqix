"""Pure policy rules converting SRM alerts and sequential degradation into breaker actions."""

from __future__ import annotations

from ..imbalance_probe.contracts import SRMProbeResult
from ..sequential_eval.contracts import SequentialVerdict
from .contracts import GuardrailThresholds


def evaluate_guardrail_breaches(
    *,
    srm_result: SRMProbeResult | None,
    seq_verdict: SequentialVerdict | None,
    thresholds: GuardrailThresholds,
) -> tuple[bool, str, str, float, float, tuple[str, ...], list[str]]:
    """Assess SRM and sequential negative guardrails to decide whether to trip killswitch.

    Returns:
        (should_trip, reason_code, trigger_metric, observed_value,
         threshold_value, blocked_variants, breach_details)
    """
    breaches: list[tuple[int, str, str, float, float, list[str], str]] = []

    if srm_result is not None and (srm_result.srm_alert or srm_result.status_code == "SRM_ALERT"):
        non_control = [
            s.variant for s in srm_result.slices if s.variant != thresholds.fallback_variant
        ]
        blocked = sorted(set(non_control) | {"*"})
        breaches.append(
            (
                1,
                "SRM_IMBALANCE_BREACH",
                "srm_p_value",
                srm_result.p_value,
                thresholds.srm_alpha,
                blocked,
                (
                    f"SRM alert on {srm_result.experiment_id}: "
                    f"chi2={srm_result.chi_square:.4f}, p={srm_result.p_value:.6g} < {thresholds.srm_alpha}"
                ),
            )
        )

    if seq_verdict is not None:
        treat_var = seq_verdict.treatment_variant
        treat_bounce = seq_verdict.treatment_stats.bounce_rate
        if treat_bounce >= thresholds.hard_bounce_ceiling:
            breaches.append(
                (
                    2,
                    "BOUNCE_CEILING_BREACH",
                    "treatment_bounce_rate",
                    treat_bounce,
                    thresholds.hard_bounce_ceiling,
                    [treat_var],
                    (
                        f"Treatment '{treat_var}' bounce rate {treat_bounce:.4f} "
                        f">= hard ceiling {thresholds.hard_bounce_ceiling:.4f}"
                    ),
                )
            )

        if seq_verdict.bounce_lift >= thresholds.max_bounce_lift and (
            seq_verdict.verdict == "DEGRADED_STOP" or treat_bounce >= thresholds.hard_bounce_ceiling
        ):
            breaches.append(
                (
                    3,
                    "BOUNCE_SPIKE_BREACH",
                    "bounce_lift",
                    seq_verdict.bounce_lift,
                    thresholds.max_bounce_lift,
                    [treat_var],
                    (
                        f"Treatment '{treat_var}' bounce lift {seq_verdict.bounce_lift:+.4f} "
                        f">= threshold {thresholds.max_bounce_lift:+.4f}"
                    ),
                )
            )

        if seq_verdict.verdict == "DEGRADED_STOP" or (
            seq_verdict.control_stats.sample_count > 0
            and seq_verdict.treatment_stats.sample_count > 0
            and seq_verdict.cuped_effect <= thresholds.max_completion_drop
            and seq_verdict.always_valid_p < 0.05
        ):
            breaches.append(
                (
                    4,
                    "SEQUENTIAL_DEGRADATION_BREACH",
                    "cuped_completion_effect",
                    seq_verdict.cuped_effect,
                    thresholds.max_completion_drop,
                    [treat_var],
                    (
                        f"Sequential mSPRT negative degradation on '{treat_var}': "
                        f"cuped_effect={seq_verdict.cuped_effect:+.4f}, "
                        f"p_av={seq_verdict.always_valid_p:.6g}"
                    ),
                )
            )

    if not breaches:
        return False, "NONE", "", 0.0, 0.0, (), []

    breaches.sort(key=lambda item: item[0])
    primary = breaches[0]
    all_blocked: set[str] = set()
    details: list[str] = []
    for item in breaches:
        all_blocked.update(item[5])
        details.append(item[6])

    return (
        True,
        primary[1],
        primary[2],
        primary[3],
        primary[4],
        tuple(sorted(all_blocked)),
        details,
    )
