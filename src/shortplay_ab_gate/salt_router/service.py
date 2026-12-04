"""Service facade coordinating audience matching, cache freshness verification, and salted routing."""

from __future__ import annotations

from ..audience_filter.service import AudienceFilterService
from ..core.gate_store import GateStore, load_policy_config
from ..domain_partition.contracts import DomainValidationError
from .contracts import (
    BatchRoutingReport,
    RoutingContext,
    RoutingOutcome,
    RoutingRequest,
)
from .hash_allocator import allocate_single, compute_salt_digest


class SaltRouterService:
    """Routes short-drama theater sessions with SQLite cache validation and killswitch enforcement."""

    def __init__(
        self,
        store: GateStore,
        audience_service: AudienceFilterService | None = None,
        policy: dict[str, object] | None = None,
    ) -> None:
        self.store = store
        self.policy = policy if policy is not None else load_policy_config()
        self.audience_service = audience_service or AudienceFilterService(store, policy=self.policy)
        self.total_slots = int(self.policy.get("total_traffic_slots", 10000))  # type: ignore[arg-type]
        self.fallback_variant = str(self.policy.get("fallback_variant", "control"))

    def _build_context(
        self,
        request: RoutingRequest,
    ) -> tuple[RoutingContext, dict[str, str]]:
        domain_row = self.store.get_domain_node(request.domain_id)
        if domain_row is None:
            raise DomainValidationError(f"Cannot route unknown domain '{request.domain_id}'")

        decision = self.audience_service.match_viewer(
            viewer=request.viewer,
            domain_id=request.domain_id,
            event_ts=request.event_ts,
        )
        killswitch = self.store.get_killswitch(request.domain_id)
        selected_schedule = (
            decision.eligible_experiments[0] if decision.eligible_experiments else None
        )

        if selected_schedule is None:
            salt_digest = compute_salt_digest(
                domain_id=domain_row["domain_id"],
                domain_salt=domain_row["salt"],
                experiment_id="NONE",
                experiment_salt="NONE",
                weights={self.fallback_variant: 1.0},
            )
        else:
            salt_digest = compute_salt_digest(
                domain_id=domain_row["domain_id"],
                domain_salt=domain_row["salt"],
                experiment_id=selected_schedule.experiment_id,
                experiment_salt=selected_schedule.salt,
                weights=selected_schedule.treatment_weights,
            )

        context = RoutingContext(
            domain_id=domain_row["domain_id"],
            domain_salt=str(domain_row["salt"]),
            domain_digest=str(domain_row["config_digest"]),
            domain_version=int(domain_row["lock_version"]),
            schedule=selected_schedule,
            salt_digest=salt_digest,
            killswitch_tripped=bool(killswitch["tripped"]),
            killswitch_version=int(killswitch["lock_version"]),
            blocked_variants=tuple(killswitch["blocked_variants"]),
            fallback_variant=self.fallback_variant,
            total_slots=self.total_slots,
        )
        return context, decision.rejected_reasons

    def route_session(
        self,
        request: RoutingRequest,
        *,
        use_cache: bool = True,
    ) -> RoutingOutcome:
        """Route a single session, rejecting any cached row whose domain/salt/killswitch digest is stale (TRAP-54)."""
        context, rejected = self._build_context(request)
        cache_status = "COMPUTED_MISS"

        if use_cache:
            cached = self.store.get_routing_cache(request.session_id, request.domain_id)
            if cached is not None:
                is_fresh = (
                    cached["domain_digest"] == context.domain_digest
                    and cached["salt_digest"] == context.salt_digest
                    and int(cached["killswitch_version"]) == context.killswitch_version
                )
                if is_fresh:
                    payload = cached["payload"]
                    return RoutingOutcome(
                        session_id=request.session_id,
                        viewer_id=request.viewer.viewer_id,
                        domain_id=request.domain_id,
                        experiment_id=str(payload["experiment_id"]),
                        variant=str(payload["variant"]),
                        raw_variant=str(payload["raw_variant"]),
                        bucket_slot=int(payload["bucket_slot"]),
                        domain_digest=context.domain_digest,
                        salt_digest=context.salt_digest,
                        killswitch_version=context.killswitch_version,
                        cache_status="CACHE_HIT",
                        fallback_reason=str(payload.get("fallback_reason", "")),
                        rejected_schedules=dict(payload.get("rejected_schedules", {})),
                    )
                cache_status = "STALE_RECOMPUTED"
                self.store.record_propagation(
                    source_module="salt_router",
                    target_module="salt_router",
                    domain_id=request.domain_id,
                    from_version=int(cached["killswitch_version"]),
                    to_version=context.killswitch_version,
                    event_kind="STALE_CACHE_REJECTED",
                    detail={
                        "session_id": request.session_id,
                        "cached_domain_digest": cached["domain_digest"],
                        "live_domain_digest": context.domain_digest,
                        "cached_salt_digest": cached["salt_digest"],
                        "live_salt_digest": context.salt_digest,
                    },
                    now_ts=request.event_ts,
                )

        outcome = allocate_single(
            request=request,
            context=context,
            cache_status=cache_status,
            rejected_schedules=rejected,
        )
        if use_cache:
            self.store.put_routing_cache(
                session_id=request.session_id,
                domain_id=request.domain_id,
                domain_digest=outcome.domain_digest,
                salt_digest=outcome.salt_digest,
                killswitch_version=outcome.killswitch_version,
                assigned_experiment_id=outcome.experiment_id,
                assigned_variant=outcome.variant,
                bucket_slot=outcome.bucket_slot,
                payload=outcome.to_dict(),
                now_ts=request.event_ts,
            )
        return outcome

    def route_batch(
        self,
        requests: list[RoutingRequest],
        *,
        use_cache: bool = True,
    ) -> BatchRoutingReport:
        """Route a batch of sessions by delegating each request independently (TRAP-53)."""
        outcomes: list[RoutingOutcome] = []
        variant_counts: dict[str, int] = {}
        cache_counts: dict[str, int] = {}
        for req in requests:
            out = self.route_session(req, use_cache=use_cache)
            outcomes.append(out)
            variant_counts[out.variant] = variant_counts.get(out.variant, 0) + 1
            cache_counts[out.cache_status] = cache_counts.get(out.cache_status, 0) + 1

        return BatchRoutingReport(
            total_requests=len(outcomes),
            variant_counts=variant_counts,
            cache_status_counts=cache_counts,
            outcomes=outcomes,
        )
