"""Public data contracts and errors for the domain_partition module."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


class DomainValidationError(ValueError):
    """Raised when domain hierarchy parameters or traffic slot budgets are invalid."""


class DomainCycleError(DomainValidationError):
    """Raised when parent-child domain inheritance forms a cycle (TRAP-20)."""

    def __init__(self, cycle_path: list[str]) -> None:
        self.cycle_path = list(cycle_path)
        chain = " -> ".join(self.cycle_path)
        super().__init__(f"Cyclic domain dependency detected: {chain}")


@dataclass(frozen=True)
class DomainSpec:
    """Declarative configuration for a mutually exclusive experiment domain."""

    domain_id: str
    parent_domain_id: str | None
    layer_name: str
    traffic_slots: int
    salt: str
    metadata: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "DomainSpec":
        parent = raw.get("parent_domain_id")
        return cls(
            domain_id=str(raw["domain_id"]).strip(),
            parent_domain_id=None if parent in (None, "") else str(parent).strip(),
            layer_name=str(raw.get("layer_name", "default_layer")).strip(),
            traffic_slots=int(raw["traffic_slots"]),
            salt=str(raw["salt"]).strip(),
            metadata=dict(raw.get("metadata") or {}),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "domain_id": self.domain_id,
            "parent_domain_id": self.parent_domain_id,
            "layer_name": self.layer_name,
            "traffic_slots": self.traffic_slots,
            "salt": self.salt,
            "metadata": dict(self.metadata),
        }


@dataclass(frozen=True)
class DomainNodeRecord:
    """Persisted domain record with optimistic lock version and canonical digest."""

    domain_id: str
    parent_domain_id: str | None
    layer_name: str
    traffic_slots: int
    salt: str
    config_digest: str
    lock_version: int
    status: str
    updated_at: int
    metadata: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def from_store_row(cls, row: dict[str, Any]) -> "DomainNodeRecord":
        return cls(
            domain_id=str(row["domain_id"]),
            parent_domain_id=row.get("parent_domain_id"),
            layer_name=str(row["layer_name"]),
            traffic_slots=int(row["traffic_slots"]),
            salt=str(row["salt"]),
            config_digest=str(row["config_digest"]),
            lock_version=int(row["lock_version"]),
            status=str(row["status"]),
            updated_at=int(row["updated_at"]),
            metadata=dict(row.get("metadata") or {}),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "domain_id": self.domain_id,
            "parent_domain_id": self.parent_domain_id,
            "layer_name": self.layer_name,
            "traffic_slots": self.traffic_slots,
            "salt": self.salt,
            "config_digest": self.config_digest,
            "lock_version": self.lock_version,
            "status": self.status,
            "updated_at": self.updated_at,
            "metadata": dict(self.metadata),
        }


@dataclass(frozen=True)
class CycleDiagnostic:
    """Structured result from hierarchy cycle inspection."""

    has_cycle: bool
    cycle_path: list[str]
    checked_nodes: int
    message: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "has_cycle": self.has_cycle,
            "cycle_path": list(self.cycle_path),
            "checked_nodes": self.checked_nodes,
            "message": self.message,
        }


@dataclass(frozen=True)
class LayerTopology:
    """Validated DAG topology of mutually exclusive theater domains."""

    roots: list[str]
    topological_order: list[str]
    depth_by_domain: dict[str, int]
    children_by_domain: dict[str, list[str]]
    slot_utilization_by_parent: dict[str, float]
    graph_digest: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "roots": list(self.roots),
            "topological_order": list(self.topological_order),
            "depth_by_domain": dict(self.depth_by_domain),
            "children_by_domain": {k: list(v) for k, v in self.children_by_domain.items()},
            "slot_utilization_by_parent": dict(self.slot_utilization_by_parent),
            "graph_digest": self.graph_digest,
        }


@dataclass(frozen=True)
class PublishReceipt:
    """Confirmation returned after publishing or updating domain configurations."""

    published_domains: list[str]
    versions: dict[str, int]
    invalidated_cache_rows: int
    topology: LayerTopology

    def to_dict(self) -> dict[str, Any]:
        return {
            "published_domains": list(self.published_domains),
            "versions": dict(self.versions),
            "invalidated_cache_rows": self.invalidated_cache_rows,
            "topology": self.topology.to_dict(),
        }
