"""Chi-square SRM goodness-of-fit engine with zero-pay and empty-exposure safety."""

from __future__ import annotations

import math

from .contracts import BucketObservation, SRMProbeResult, SliceHealthMetric


def _gamma_p_series(a: float, x: float) -> float:
    """Regularized lower incomplete gamma P(a, x) via series expansion (x < a + 1)."""
    if x <= 0.0:
        return 0.0
    gln = math.lgamma(a)
    ap = a
    term = 1.0 / a
    total = term
    for _ in range(200):
        ap += 1.0
        term *= x / ap
        total += term
        if abs(term) < abs(total) * 1e-12:
            break
    val = total * math.exp(-x + a * math.log(x) - gln)
    return min(1.0, max(0.0, val))


def _gamma_q_continued_fraction(a: float, x: float) -> float:
    """Regularized upper incomplete gamma Q(a, x) via modified Lentz continued fraction."""
    gln = math.lgamma(a)
    fpmin = 1e-300
    b = x + 1.0 - a
    c = 1.0 / fpmin
    d = 1.0 / b if abs(b) > fpmin else 1.0 / fpmin
    h = d
    for idx in range(1, 200):
        an = -idx * (idx - a)
        b += 2.0
        d = an * d + b
        if abs(d) < fpmin:
            d = fpmin
        c = b + an / c
        if abs(c) < fpmin:
            c = fpmin
        d = 1.0 / d
        delta = d * c
        h *= delta
        if abs(delta - 1.0) < 1e-12:
            break
    val = math.exp(-x + a * math.log(x) - gln) * h
    return min(1.0, max(0.0, val))


def chi_square_survival(chi2: float, df: int) -> float:
    """Upper-tail p-value P(Chi2_df >= chi2) implemented strictly with stdlib math."""
    if df <= 0 or chi2 <= 0.0:
        return 1.0
    if df == 1:
        return math.erfc(math.sqrt(chi2 / 2.0))
    if df == 2:
        return math.exp(-chi2 / 2.0)
    a = df / 2.0
    x = chi2 / 2.0
    if x < a + 1.0:
        return max(0.0, min(1.0, 1.0 - _gamma_p_series(a, x)))
    return _gamma_q_continued_fraction(a, x)


def safe_ratio(numerator: float, denominator: float) -> float:
    """Safe division returning 0.0 instead of raising ZeroDivisionError or producing NaN."""
    if denominator <= 0.0 or not math.isfinite(denominator) or not math.isfinite(numerator):
        return 0.0
    result = numerator / denominator
    return result if math.isfinite(result) else 0.0


def build_slice_metric(
    obs: BucketObservation,
    expected_share: float,
    total_exposures: int,
) -> SliceHealthMetric:
    """Compute zero-safe bounce, completion, pay conversion, and ARPPU for one slice (TRAP-43)."""
    if obs.exposures <= 0:
        return SliceHealthMetric(
            variant=obs.variant,
            exposures=0,
            expected_share=expected_share,
            observed_share=0.0,
            bounce_rate=0.0,
            completion_rate=0.0,
            pay_conversion_rate=0.0,
            arppu_cents=0.0,
            slice_status="EMPTY_EXPOSURE_SLICE",
        )

    observed_share = safe_ratio(float(obs.exposures), float(total_exposures))
    bounce_rate = safe_ratio(float(obs.bounces), float(obs.exposures))
    completion_rate = safe_ratio(float(obs.completions), float(obs.exposures))
    pay_conv = safe_ratio(float(obs.paid_users), float(obs.exposures))
    arppu = safe_ratio(float(obs.paid_cents), float(obs.paid_users))

    if obs.paid_users <= 0 or obs.paid_cents <= 0:
        slice_status = "ZERO_PAY_SLICE"
    else:
        slice_status = "HEALTHY_SLICE"

    return SliceHealthMetric(
        variant=obs.variant,
        exposures=obs.exposures,
        expected_share=expected_share,
        observed_share=observed_share,
        bounce_rate=bounce_rate,
        completion_rate=completion_rate,
        pay_conversion_rate=pay_conv,
        arppu_cents=arppu,
        slice_status=slice_status,
    )


def evaluate_srm_probe(
    experiment_id: str,
    observations: list[BucketObservation],
    expected_weights: dict[str, float],
    *,
    alpha: float = 0.001,
    min_exposures: int = 20,
) -> SRMProbeResult:
    """Run Pearson chi-square SRM probe with explicit empty-exposure and zero-pay codes (TRAP-43)."""
    if not expected_weights:
        return SRMProbeResult(
            experiment_id=experiment_id,
            total_exposures=0,
            chi_square=0.0,
            degrees_of_freedom=0,
            p_value=1.0,
            alpha=alpha,
            srm_alert=False,
            status_code="INVALID_EXPECTED_WEIGHTS",
            slices=[],
            diagnostics=["Expected weight map is empty"],
        )

    weight_total = sum(max(0.0, float(v)) for v in expected_weights.values())
    if weight_total <= 0.0:
        return SRMProbeResult(
            experiment_id=experiment_id,
            total_exposures=0,
            chi_square=0.0,
            degrees_of_freedom=0,
            p_value=1.0,
            alpha=alpha,
            srm_alert=False,
            status_code="INVALID_EXPECTED_WEIGHTS",
            slices=[],
            diagnostics=["Sum of expected weights must be positive"],
        )

    norm_weights = {
        k: max(0.0, float(v)) / weight_total for k, v in sorted(expected_weights.items())
    }
    obs_map = {obs.variant: obs for obs in observations}
    aligned_obs: list[BucketObservation] = []
    for variant in sorted(norm_weights):
        aligned_obs.append(obs_map.get(variant, BucketObservation(variant=variant, exposures=0)))

    total_exposures = sum(max(0, o.exposures) for o in aligned_obs)
    slices = [
        build_slice_metric(o, norm_weights[o.variant], total_exposures) for o in aligned_obs
    ]

    if total_exposures == 0:
        return SRMProbeResult(
            experiment_id=experiment_id,
            total_exposures=0,
            chi_square=0.0,
            degrees_of_freedom=max(0, len(norm_weights) - 1),
            p_value=1.0,
            alpha=alpha,
            srm_alert=False,
            status_code="EMPTY_EXPOSURE_SLICE",
            slices=slices,
            diagnostics=["All experiment arms have zero exposures; skipped chi-square division"],
        )

    chi2 = 0.0
    active_arms = 0
    for obs in aligned_obs:
        expected_count = total_exposures * norm_weights[obs.variant]
        if expected_count > 0.0:
            diff = float(obs.exposures) - expected_count
            chi2 += (diff * diff) / expected_count
            active_arms += 1

    df = max(1, active_arms - 1)
    p_value = chi_square_survival(chi2, df)
    diagnostics: list[str] = []

    if total_exposures < min_exposures:
        diagnostics.append(
            f"Total exposures {total_exposures} below minimum SRM threshold {min_exposures}"
        )
        return SRMProbeResult(
            experiment_id=experiment_id,
            total_exposures=total_exposures,
            chi_square=chi2,
            degrees_of_freedom=df,
            p_value=p_value,
            alpha=alpha,
            srm_alert=False,
            status_code="INSUFFICIENT_EXPOSURES",
            slices=slices,
            diagnostics=diagnostics,
        )

    srm_alert = p_value < alpha
    all_zero_pay = all(s.slice_status == "ZERO_PAY_SLICE" for s in slices if s.exposures > 0)
    has_empty_arm = any(s.slice_status == "EMPTY_EXPOSURE_SLICE" for s in slices)

    if srm_alert:
        status_code = "SRM_ALERT"
        diagnostics.append(
            f"Sample ratio mismatch detected: chi2={chi2:.4f}, df={df}, p={p_value:.6g} < {alpha}"
        )
    elif has_empty_arm:
        status_code = "PARTIAL_EMPTY_SLICE"
        diagnostics.append("One or more arms have zero exposures")
    elif all_zero_pay:
        status_code = "ZERO_PAY_SLICE"
        diagnostics.append("Traffic split balanced, but paid_users == 0 across all slices")
    else:
        status_code = "HEALTHY"
        diagnostics.append("Traffic split matches expected weights within tolerance")

    return SRMProbeResult(
        experiment_id=experiment_id,
        total_exposures=total_exposures,
        chi_square=chi2,
        degrees_of_freedom=df,
        p_value=p_value,
        alpha=alpha,
        srm_alert=srm_alert,
        status_code=status_code,
        slices=slices,
        diagnostics=diagnostics,
    )
