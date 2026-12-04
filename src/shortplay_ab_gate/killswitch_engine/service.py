"""Service facade for guardrail killswitch enforcement, optimistic locking, and cache invalidation."""

from __future__ import annotations

from ..core.gate_store import GateStore, load_policy_config
from ..domain_partition.contracts import DomainValidationError
from ..imbalance_probe.contracts import SRMProbeResult
from ..sequential_eval.contracts import SequentialVerdict
from .breaker_policy import evaluate_guardrail_breaches
from .contracts import BreakerDecision, GuardrailThresholds, KillswitchState


class KillswitchService:
    """Persists negative-guardrail killswitches in SQLite and propagates blocks to routing."""

    def __init__(self, store: GateStore, policy: dict[str, object] | None = None) -> None:
        self.store = store
        self.policy = policy if policy is not None else load_policy_config()
        self.thresholds = GuardrailThresholds.from_policy(self.policy)

    def get_state(self, domain_id: str) -> KillswitchState:
        """Read current persisted killswitch state for a domain."""
        return KillswitchState.from_store_row(self.store.get_killswitch(domain_id))

    def trip_manual(
        self,
        domain_id: str,
        *,
        blocked_variants: list[str],
        reason_code: str,
        expected_version: int,
        trigger_metric: str = "manual_override",
        observed_value: float = 1.0,
        threshold_value: float = 0.0,
        operator: str = "oncall_engineer",
        now_ts: int | None = None,
    ) -> BreakerDecision:
        """Manually trip a domain killswitch under optimistic locking (TRAP-26)."""
        if self.store.get_domain_node(domain_id) is None:
            raise DomainValidationError(f"Cannot trip killswitch for unknown domain '{domain_id}'")
        if not blocked_variants:
            blocked_variants = ["*"]

        prev_ver, new_ver = self.store.save_killswitch_with_lock(
            domain_id=domain_id,
            tripped=True,
            blocked_variants=blocked_variants,
            reason_code=reason_code,
            trigger_metric=trigger_metric,
            observed_value=observed_value,
            threshold_value=threshold_value,
            expected_version=expected_version,
            operator=operator,
            now_ts=now_ts,
        )
        cleared = self.store.invalidate_routing_cache(domain_id)
        self.store.record_propagation(
            source_module="killswitch_engine",
            target_module="salt_router",
            domain_id=domain_id,
            from_version=prev_ver,
            to_version=new_ver,
            event_kind="KILLSWITCH_TRIPPED",
            detail={
                "reason_code": reason_code,
                "blocked_variants": sorted(set(blocked_variants)),
                "cleared_cache_rows": cleared,
                "operator": operator,
            },
            now_ts=now_ts,
        )
        state = self.get_state(domain_id)
        return BreakerDecision(
            domain_id=domain_id,
            should_trip=True,
            reason_code=reason_code,
            trigger_metric=trigger_metric,
            observed_value=observed_value,
            threshold_value=threshold_value,
            blocked_variants=state.blocked_variants,
            state=state,
            invalidated_cache_rows=cleared,
            breach_details=[f"Manual killswitch tripped by {operator}: {reason_code}"],
        )

    def reset_killswitch(
        self,
        domain_id: str,
        *,
        expected_version: int,
        operator: str = "release_reviewer",
        now_ts: int | None = None,
    ) -> KillswitchState:
        """Clear a tripped killswitch under optimistic locking (TRAP-26) and invalidate cache."""
        if self.store.get_domain_node(domain_id) is None:
            raise DomainValidationError(f"Cannot reset killswitch for unknown domain '{domain_id}'")
        prev_ver, new_ver = self.store.save_killswitch_with_lock(
            domain_id=domain_id,
            tripped=False,
            blocked_variants=[],
            reason_code="RESET_CLEARED",
            trigger_metric="manual_reset",
            observed_value=0.0,
            threshold_value=0.0,
            expected_version=expected_version,
            operator=operator,
            now_ts=now_ts,
        )
        cleared = self.store.invalidate_routing_cache(domain_id)
        self.store.record_propagation(
            source_module="killswitch_engine",
            target_module="salt_router",
            domain_id=domain_id,
            from_version=prev_ver,
            to_version=new_ver,
            event_kind="KILLSWITCH_RESET",
            detail={"operator": operator, "cleared_cache_rows": cleared},
            now_ts=now_ts,
        )
        return self.get_state(domain_id)

    def evaluate_and_enforce(
        self,
        domain_id: str,
        *,
        srm_result: SRMProbeResult | None = None,
        seq_verdict: SequentialVerdict | None = None,
        thresholds: GuardrailThresholds | None = None,
        expected_version: int | None = None,
        operator: str = "auto_guardrail",
        now_ts: int | None = None,
    ) -> BreakerDecision:
        """Evaluate negative guardrails and persist a tripped killswitch when thresholds breach."""
        if self.store.get_domain_node(domain_id) is None:
            raise DomainValidationError(f"Unknown domain_id for guardrail check: '{domain_id}'")

        active_thresholds = thresholds or self.thresholds
        current_state = self.get_state(domain_id)
        (
            should_trip,
            reason_code,
            trigger_metric,
            observed_value,
            threshold_value,
            blocked_variants,
            breach_details,
        ) = evaluate_guardrail_breaches(
            srm_result=srm_result,
            seq_verdict=seq_verdict,
            thresholds=active_thresholds,
        )

        if not should_trip:
            return BreakerDecision(
                domain_id=domain_id,
                should_trip=False,
                reason_code="NONE",
                trigger_metric="",
                observed_value=0.0,
                threshold_value=0.0,
                blocked_variants=current_state.blocked_variants,
                state=current_state,
                invalidated_cache_rows=0,
                breach_details=[],
            )

        lock_ver = (
            current_state.lock_version if expected_version is None else expected_version
        )
        prev_ver, new_ver = self.store.save_killswitch_with_lock(
            domain_id=domain_id,
            tripped=True,
            blocked_variants=list(blocked_variants),
            reason_code=reason_code,
            trigger_metric=trigger_metric,
            observed_value=observed_value,
            threshold_value=threshold_value,
            expected_version=lock_ver,
            operator=operator,
            now_ts=now_ts,
        )
        cleared = self.store.invalidate_routing_cache(domain_id)
        self.store.record_propagation(
            source_module="killswitch_engine",
            target_module="salt_router",
            domain_id=domain_id,
            from_version=prev_ver,
            to_version=new_ver,
            event_kind="GUARDRAIL_KILLSWITCH_TRIPPED",
            detail={
                "reason_code": reason_code,
                "trigger_metric": trigger_metric,
                "observed_value": round(observed_value, 6),
                "threshold_value": round(threshold_value, 6),
                "blocked_variants": list(blocked_variants),
                "cleared_cache_rows": cleared,
            },
            now_ts=now_ts,
        )
        updated_state = self.get_state(domain_id)
        return BreakerDecision(
            domain_id=domain_id,
            should_trip=True,
            reason_code=reason_code,
            trigger_metric=trigger_metric,
            observed_value=observed_value,
            threshold_value=threshold_value,
            blocked_variants=updated_state.blocked_variants,
            state=updated_state,
            invalidated_cache_rows=cleared,
            breach_details=breach_details,
        )
