"""Decision synthesizer and SHA-256 tamper-evident receipt ledger for rollout dockets."""

from __future__ import annotations

import hashlib
import json
from typing import Any

from .contracts import DocketVerification, RolloutDocket


def decide_rollout_action(
    *,
    schedule_conflicted: bool,
    killswitch_tripped: bool,
    srm_status: str,
    eval_verdict: str,
) -> tuple[str, str]:
    """Synthesize final rollout gate decision from schedule, killswitch, SRM, and sequential signals."""
    if schedule_conflicted:
        return "BLOCKED_SCHEDULE_CONFLICT", "Overlapping schedules inside domain block ramp"
    if killswitch_tripped or srm_status == "SRM_ALERT" or eval_verdict == "DEGRADED_STOP":
        return "STOP_LOSS_TRIPPED", "Negative guardrail or SRM breach triggered stop-loss"
    if srm_status in ("EMPTY_EXPOSURE_SLICE", "PARTIAL_EMPTY_SLICE", "INSUFFICIENT_EXPOSURES"):
        return "HOLD_LOW_TRAFFIC", f"Awaiting sufficient exposures ({srm_status})"
    if srm_status == "ACTIVITY_DEPTH_SHIFT":
        # Viewer-unit traffic is balanced; row-level imbalance is the strategy-driven
        # binge depth increment and must not masquerade as a traffic mismatch.
        if eval_verdict == "POSITIVE_SHIP":
            return (
                "APPROVE_RAMP",
                "Viewer-unit SRM healthy; episode-row imbalance explained by binge depth "
                f"shift; cluster sequential lift confirmed ({eval_verdict})",
            )
        return (
            "HOLD_MONITOR",
            f"Binge activity depth shift classified at viewer-unit SRM (traffic balanced); "
            f"continue cluster monitoring ({eval_verdict})",
        )
    if eval_verdict == "POSITIVE_SHIP":
        return "APPROVE_RAMP", "Guardrails healthy and sequential lift confirmed"
    return "HOLD_MONITOR", f"Continue monitoring ({eval_verdict}, srm={srm_status})"


def compute_docket_receipt_hash(
    *,
    docket_id: str,
    domain_id: str,
    experiment_id: str,
    decision: str,
    domain_version: int,
    killswitch_version: int,
    srm_status: str,
    eval_verdict: str,
    audit_trail: dict[str, Any],
    created_at: int,
) -> str:
    """Compute canonical SHA-256 receipt digest over all immutable docket fields."""
    canonical = {
        "docket_id": docket_id,
        "domain_id": domain_id,
        "experiment_id": experiment_id,
        "decision": decision,
        "domain_version": int(domain_version),
        "killswitch_version": int(killswitch_version),
        "srm_status": srm_status,
        "eval_verdict": eval_verdict,
        "audit_trail": audit_trail,
        "created_at": int(created_at),
    }
    encoded = json.dumps(canonical, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()[:32]


def build_rollout_docket(
    *,
    docket_id: str,
    domain_id: str,
    experiment_id: str,
    decision: str,
    domain_version: int,
    killswitch_version: int,
    srm_status: str,
    eval_verdict: str,
    audit_trail: dict[str, Any],
    created_at: int,
) -> RolloutDocket:
    """Create a RolloutDocket sealed with its canonical receipt hash."""
    receipt = compute_docket_receipt_hash(
        docket_id=docket_id,
        domain_id=domain_id,
        experiment_id=experiment_id,
        decision=decision,
        domain_version=domain_version,
        killswitch_version=killswitch_version,
        srm_status=srm_status,
        eval_verdict=eval_verdict,
        audit_trail=audit_trail,
        created_at=created_at,
    )
    return RolloutDocket(
        docket_id=docket_id,
        domain_id=domain_id,
        experiment_id=experiment_id,
        decision=decision,
        domain_version=domain_version,
        killswitch_version=killswitch_version,
        srm_status=srm_status,
        eval_verdict=eval_verdict,
        audit_trail=audit_trail,
        receipt_hash=receipt,
        created_at=created_at,
    )


def verify_docket_receipt(docket: RolloutDocket) -> DocketVerification:
    """Verify that a stored docket's receipt hash still matches its persisted payload."""
    expected = compute_docket_receipt_hash(
        docket_id=docket.docket_id,
        domain_id=docket.domain_id,
        experiment_id=docket.experiment_id,
        decision=docket.decision,
        domain_version=docket.domain_version,
        killswitch_version=docket.killswitch_version,
        srm_status=docket.srm_status,
        eval_verdict=docket.eval_verdict,
        audit_trail=docket.audit_trail,
        created_at=docket.created_at,
    )
    valid = expected == docket.receipt_hash
    msg = (
        "Docket receipt hash verified intact"
        if valid
        else f"Receipt mismatch: expected {expected}, found {docket.receipt_hash}"
    )
    return DocketVerification(
        docket_id=docket.docket_id,
        valid=valid,
        expected_hash=expected,
        actual_hash=docket.receipt_hash,
        message=msg,
    )
