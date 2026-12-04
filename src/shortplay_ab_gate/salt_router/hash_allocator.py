"""Pure deterministic SHA-256 salted bucket allocator guaranteeing strict batch invariance."""

from __future__ import annotations

import hashlib
import json

from .contracts import RoutingContext, RoutingOutcome, RoutingRequest


def compute_salt_digest(
    domain_id: str,
    domain_salt: str,
    experiment_id: str,
    experiment_salt: str,
    weights: dict[str, float],
) -> str:
    """Compute canonical digest binding domain salt, experiment salt, and variant weights."""
    payload = {
        "domain_id": domain_id,
        "domain_salt": domain_salt,
        "experiment_id": experiment_id,
        "experiment_salt": experiment_salt,
        "weights": {k: round(float(v), 8) for k, v in sorted(weights.items())},
    }
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()[:24]


def deterministic_slot(
    viewer_id: str,
    domain_id: str,
    domain_salt: str,
    experiment_salt: str,
    total_slots: int = 10000,
) -> int:
    """Map viewer identity and composite salts into a deterministic slot in [0, total_slots)."""
    if total_slots <= 0:
        raise ValueError("total_slots must be positive")
    key = f"{domain_id}|{domain_salt}|{experiment_salt}|{viewer_id}"
    digest_bytes = hashlib.sha256(key.encode("utf-8")).digest()
    numeric = int.from_bytes(digest_bytes[:8], byteorder="big", signed=False)
    return numeric % total_slots


def select_variant_for_slot(
    bucket_slot: int,
    weights: dict[str, float],
    total_slots: int = 10000,
) -> str:
    """Select variant by cumulative integer slot boundaries in sorted variant order."""
    ordered = sorted(weights.items(), key=lambda item: item[0])
    cumulative = 0
    chosen = ordered[-1][0]
    for idx, (variant, weight) in enumerate(ordered):
        if idx == len(ordered) - 1:
            return variant
        span = int(round(float(weight) * total_slots))
        cumulative += span
        if bucket_slot < cumulative:
            return variant
    return chosen


def allocate_single(
    request: RoutingRequest,
    context: RoutingContext,
    *,
    cache_status: str = "COMPUTED_MISS",
    rejected_schedules: dict[str, str] | None = None,
) -> RoutingOutcome:
    """Pure single-session routing kernel with zero cross-request side effects (TRAP-53)."""
    rejected = dict(rejected_schedules or {})
    if context.schedule is None:
        return RoutingOutcome(
            session_id=request.session_id,
            viewer_id=request.viewer.viewer_id,
            domain_id=request.domain_id,
            experiment_id="NONE",
            variant=context.fallback_variant,
            raw_variant=context.fallback_variant,
            bucket_slot=-1,
            domain_digest=context.domain_digest,
            salt_digest=context.salt_digest,
            killswitch_version=context.killswitch_version,
            cache_status=cache_status,
            fallback_reason="NO_ELIGIBLE_SCHEDULE",
            rejected_schedules=rejected,
        )

    schedule = context.schedule
    slot = deterministic_slot(
        viewer_id=request.viewer.viewer_id,
        domain_id=context.domain_id,
        domain_salt=context.domain_salt,
        experiment_salt=schedule.salt,
        total_slots=context.total_slots,
    )
    raw_variant = select_variant_for_slot(
        bucket_slot=slot,
        weights=schedule.treatment_weights,
        total_slots=context.total_slots,
    )
    final_variant = raw_variant
    fallback_reason = ""
    if context.killswitch_tripped and (
        raw_variant in context.blocked_variants
        or ("*" in context.blocked_variants and raw_variant != context.fallback_variant)
    ):
        final_variant = context.fallback_variant
        fallback_reason = "KILLSWITCH_BLOCKED"

    return RoutingOutcome(
        session_id=request.session_id,
        viewer_id=request.viewer.viewer_id,
        domain_id=context.domain_id,
        experiment_id=schedule.experiment_id,
        variant=final_variant,
        raw_variant=raw_variant,
        bucket_slot=slot,
        domain_digest=context.domain_digest,
        salt_digest=context.salt_digest,
        killswitch_version=context.killswitch_version,
        cache_status=cache_status,
        fallback_reason=fallback_reason,
        rejected_schedules=rejected,
    )


def allocate_batch(
    requests: list[RoutingRequest],
    contexts: list[RoutingContext],
    *,
    rejected_list: list[dict[str, str]] | None = None,
) -> list[RoutingOutcome]:
    """Route a batch by invoking allocate_single independently per item (TRAP-53)."""
    if len(requests) != len(contexts):
        raise ValueError("requests and contexts must have identical length")
    outcomes: list[RoutingOutcome] = []
    for idx, (req, ctx) in enumerate(zip(requests, contexts)):
        rej = rejected_list[idx] if rejected_list is not None else None
        outcomes.append(allocate_single(req, ctx, rejected_schedules=rej))
    return outcomes
