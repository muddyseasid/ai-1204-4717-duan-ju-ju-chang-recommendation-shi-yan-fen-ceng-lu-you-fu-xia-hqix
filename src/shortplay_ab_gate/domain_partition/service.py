"""Service facade for publishing, querying, and updating mutually exclusive experiment domains."""

from __future__ import annotations

from typing import Any

from ..core.gate_store import GateStore
from .contracts import (
    CycleDiagnostic,
    DomainNodeRecord,
    DomainSpec,
    DomainValidationError,
    LayerTopology,
    PublishReceipt,
)
from .graph_engine import (
    build_layer_topology,
    compute_domain_digest,
    detect_domain_cycle,
    validate_domain_spec,
)


class DomainPartitionService:
    """Manages versioned experiment domain trees backed by SQLite WAL persistence."""

    def __init__(self, store: GateStore, max_slots: int = 10000) -> None:
        self.store = store
        self.max_slots = max_slots

    def inspect_cycles(self, specs: list[DomainSpec]) -> CycleDiagnostic:
        """Inspect candidate domain specs for circular parent references."""
        return detect_domain_cycle(specs)

    def publish_topology(
        self,
        specs: list[DomainSpec],
        *,
        expected_versions: dict[str, int] | None = None,
        now_ts: int | None = None,
    ) -> PublishReceipt:
        """Validate a complete hierarchy DAG and persist nodes with optimistic locking."""
        topology = build_layer_topology(specs, max_slots=self.max_slots)
        by_id = {spec.domain_id: spec for spec in specs}
        expected_map = expected_versions or {}
        versions: dict[str, int] = {}
        total_invalidated = 0

        for domain_id in topology.topological_order:
            spec = by_id[domain_id]
            digest = compute_domain_digest(spec)
            existing = self.store.get_domain_node(domain_id)
            if domain_id in expected_map:
                exp_ver: int | None = expected_map[domain_id]
            elif existing is None:
                exp_ver = 0
            else:
                exp_ver = int(existing["lock_version"])

            prev_ver, new_ver = self.store.upsert_domain_node(
                domain_id=spec.domain_id,
                parent_domain_id=spec.parent_domain_id,
                layer_name=spec.layer_name,
                traffic_slots=spec.traffic_slots,
                salt=spec.salt,
                config_digest=digest,
                expected_version=exp_ver,
                metadata=spec.metadata,
                now_ts=now_ts,
            )
            versions[domain_id] = new_ver
            digest_changed = existing is not None and existing["config_digest"] != digest
            if digest_changed:
                cleared = self.store.invalidate_routing_cache(domain_id)
                total_invalidated += cleared
                self.store.record_propagation(
                    source_module="domain_partition",
                    target_module="salt_router",
                    domain_id=domain_id,
                    from_version=prev_ver,
                    to_version=new_ver,
                    event_kind="DOMAIN_CONFIG_ROTATED",
                    detail={
                        "old_digest": existing["config_digest"],
                        "new_digest": digest,
                        "cleared_cache_rows": cleared,
                    },
                    now_ts=now_ts,
                )

        return PublishReceipt(
            published_domains=list(topology.topological_order),
            versions=versions,
            invalidated_cache_rows=total_invalidated,
            topology=topology,
        )

    def update_domain_salt(
        self,
        domain_id: str,
        new_salt: str,
        expected_version: int,
        *,
        now_ts: int | None = None,
    ) -> DomainNodeRecord:
        """Rotate domain routing salt under optimistic locking and invalidate stale cache."""
        if not new_salt or not new_salt.strip():
            raise DomainValidationError("new_salt must not be empty")
        current = self.store.get_domain_node(domain_id)
        if current is None:
            raise DomainValidationError(f"Unknown domain_id: '{domain_id}'")

        updated_spec = DomainSpec(
            domain_id=current["domain_id"],
            parent_domain_id=current["parent_domain_id"],
            layer_name=current["layer_name"],
            traffic_slots=int(current["traffic_slots"]),
            salt=new_salt.strip(),
            metadata=dict(current["metadata"]),
        )
        validate_domain_spec(updated_spec, max_slots=self.max_slots)
        new_digest = compute_domain_digest(updated_spec)

        prev_ver, new_ver = self.store.upsert_domain_node(
            domain_id=updated_spec.domain_id,
            parent_domain_id=updated_spec.parent_domain_id,
            layer_name=updated_spec.layer_name,
            traffic_slots=updated_spec.traffic_slots,
            salt=updated_spec.salt,
            config_digest=new_digest,
            expected_version=expected_version,
            status=current["status"],
            metadata=updated_spec.metadata,
            now_ts=now_ts,
        )
        cleared = self.store.invalidate_routing_cache(domain_id)
        self.store.record_propagation(
            source_module="domain_partition",
            target_module="salt_router",
            domain_id=domain_id,
            from_version=prev_ver,
            to_version=new_ver,
            event_kind="DOMAIN_SALT_UPDATED",
            detail={
                "old_salt": current["salt"],
                "new_salt": updated_spec.salt,
                "new_digest": new_digest,
                "cleared_cache_rows": cleared,
            },
            now_ts=now_ts,
        )
        refreshed = self.store.get_domain_node(domain_id)
        assert refreshed is not None
        return DomainNodeRecord.from_store_row(refreshed)

    def update_domain_parent(
        self,
        domain_id: str,
        new_parent_id: str | None,
        expected_version: int,
        *,
        now_ts: int | None = None,
    ) -> DomainNodeRecord:
        """Re-parent an existing domain after verifying the full graph stays acyclic."""
        rows = self.store.list_domain_nodes()
        by_id = {r["domain_id"]: r for r in rows}
        if domain_id not in by_id:
            raise DomainValidationError(f"Unknown domain_id: '{domain_id}'")

        candidate_specs: list[DomainSpec] = []
        for did, row in by_id.items():
            parent = new_parent_id if did == domain_id else row["parent_domain_id"]
            candidate_specs.append(
                DomainSpec(
                    domain_id=did,
                    parent_domain_id=parent,
                    layer_name=row["layer_name"],
                    traffic_slots=int(row["traffic_slots"]),
                    salt=row["salt"],
                    metadata=dict(row["metadata"]),
                )
            )
        build_layer_topology(candidate_specs, max_slots=self.max_slots)

        target_spec = next(s for s in candidate_specs if s.domain_id == domain_id)
        new_digest = compute_domain_digest(target_spec)
        prev_ver, new_ver = self.store.upsert_domain_node(
            domain_id=target_spec.domain_id,
            parent_domain_id=target_spec.parent_domain_id,
            layer_name=target_spec.layer_name,
            traffic_slots=target_spec.traffic_slots,
            salt=target_spec.salt,
            config_digest=new_digest,
            expected_version=expected_version,
            status=by_id[domain_id]["status"],
            metadata=target_spec.metadata,
            now_ts=now_ts,
        )
        cleared = self.store.invalidate_routing_cache(domain_id)
        self.store.record_propagation(
            source_module="domain_partition",
            target_module="salt_router",
            domain_id=domain_id,
            from_version=prev_ver,
            to_version=new_ver,
            event_kind="DOMAIN_REPARENTED",
            detail={
                "old_parent": by_id[domain_id]["parent_domain_id"],
                "new_parent": new_parent_id,
                "cleared_cache_rows": cleared,
            },
            now_ts=now_ts,
        )
        refreshed = self.store.get_domain_node(domain_id)
        assert refreshed is not None
        return DomainNodeRecord.from_store_row(refreshed)

    def get_domain(self, domain_id: str) -> DomainNodeRecord | None:
        row = self.store.get_domain_node(domain_id)
        return DomainNodeRecord.from_store_row(row) if row else None

    def list_domains(self) -> list[DomainNodeRecord]:
        return [DomainNodeRecord.from_store_row(r) for r in self.store.list_domain_nodes()]

    def current_topology(self) -> LayerTopology:
        records = self.list_domains()
        specs = [
            DomainSpec(
                domain_id=r.domain_id,
                parent_domain_id=r.parent_domain_id,
                layer_name=r.layer_name,
                traffic_slots=r.traffic_slots,
                salt=r.salt,
                metadata=r.metadata,
            )
            for r in records
        ]
        return build_layer_topology(specs, max_slots=self.max_slots)

    def ancestor_chain(self, domain_id: str) -> list[DomainNodeRecord]:
        """Return the inheritance chain from root down to domain_id."""
        chain: list[DomainNodeRecord] = []
        visited: set[str] = set()
        cursor: str | None = domain_id
        while cursor is not None:
            if cursor in visited:
                raise DomainValidationError(f"Cycle encountered while resolving '{domain_id}'")
            visited.add(cursor)
            node = self.get_domain(cursor)
            if node is None:
                raise DomainValidationError(f"Missing domain in chain: '{cursor}'")
            chain.append(node)
            cursor = node.parent_domain_id
        chain.reverse()
        return chain
