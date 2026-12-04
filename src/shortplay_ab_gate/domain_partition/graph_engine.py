"""Graph builder, 3-color DFS cycle detector, and traffic-slot validator for domain layering."""

from __future__ import annotations

import hashlib
import json
from collections import deque

from .contracts import (
    CycleDiagnostic,
    DomainCycleError,
    DomainSpec,
    DomainValidationError,
    LayerTopology,
)


def compute_domain_digest(spec: DomainSpec) -> str:
    """Compute a deterministic SHA-256 fingerprint for a single domain definition."""
    canonical = {
        "domain_id": spec.domain_id,
        "parent_domain_id": spec.parent_domain_id,
        "layer_name": spec.layer_name,
        "traffic_slots": spec.traffic_slots,
        "salt": spec.salt,
        "metadata": spec.metadata,
    }
    raw = json.dumps(canonical, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]


def validate_domain_spec(spec: DomainSpec, max_slots: int = 10000) -> None:
    """Validate identifier format, salt presence, and traffic slot bounds."""
    if not spec.domain_id:
        raise DomainValidationError("domain_id must not be empty")
    if not spec.salt:
        raise DomainValidationError(f"domain '{spec.domain_id}' requires a non-empty salt")
    if not spec.layer_name:
        raise DomainValidationError(f"domain '{spec.domain_id}' requires a layer_name")
    if spec.traffic_slots <= 0 or spec.traffic_slots > max_slots:
        raise DomainValidationError(
            f"domain '{spec.domain_id}' traffic_slots={spec.traffic_slots} "
            f"must be within [1, {max_slots}]"
        )


def detect_domain_cycle(specs: list[DomainSpec]) -> CycleDiagnostic:
    """Detect cycles in parent-child domain inheritance using 3-color DFS (TRAP-20)."""
    nodes = {spec.domain_id: spec for spec in specs}
    # Directed edge: domain -> parent_domain_id (inheritance lookup path).
    color: dict[str, int] = {did: 0 for did in nodes}
    trail: list[str] = []

    def dfs(node_id: str) -> list[str] | None:
        color[node_id] = 1
        trail.append(node_id)
        parent = nodes[node_id].parent_domain_id
        if parent is not None and parent in nodes:
            if color[parent] == 1:
                idx = trail.index(parent)
                return trail[idx:] + [parent]
            if color[parent] == 0:
                found = dfs(parent)
                if found is not None:
                    return found
        trail.pop()
        color[node_id] = 2
        return None

    for domain_id in sorted(nodes):
        if color[domain_id] == 0:
            cycle = dfs(domain_id)
            if cycle is not None:
                chain = " -> ".join(cycle)
                return CycleDiagnostic(
                    has_cycle=True,
                    cycle_path=cycle,
                    checked_nodes=len(nodes),
                    message=f"Detected inheritance cycle: {chain}",
                )

    return CycleDiagnostic(
        has_cycle=False,
        cycle_path=[],
        checked_nodes=len(nodes),
        message="Domain dependency graph is acyclic (DAG)",
    )


def build_layer_topology(specs: list[DomainSpec], max_slots: int = 10000) -> LayerTopology:
    """Validate a full domain hierarchy and return its topological layout."""
    if not specs:
        raise DomainValidationError("At least one domain specification is required")

    by_id: dict[str, DomainSpec] = {}
    for spec in specs:
        validate_domain_spec(spec, max_slots=max_slots)
        if spec.domain_id in by_id:
            raise DomainValidationError(f"Duplicate domain_id in batch: '{spec.domain_id}'")
        by_id[spec.domain_id] = spec

    cycle_diag = detect_domain_cycle(specs)
    if cycle_diag.has_cycle:
        raise DomainCycleError(cycle_diag.cycle_path)

    children: dict[str, list[str]] = {did: [] for did in by_id}
    roots: list[str] = []
    for did in sorted(by_id):
        parent = by_id[did].parent_domain_id
        if parent is None:
            roots.append(did)
        else:
            if parent not in by_id:
                raise DomainValidationError(
                    f"domain '{did}' references missing parent '{parent}'"
                )
            children[parent].append(did)

    if not roots:
        raise DomainValidationError("Domain hierarchy must contain at least one root domain")

    # Validate traffic slot conservation: sum(children.slots) <= parent.slots.
    slot_util: dict[str, float] = {}
    for parent_id, child_ids in sorted(children.items()):
        if not child_ids:
            continue
        allocated = sum(by_id[cid].traffic_slots for cid in child_ids)
        capacity = by_id[parent_id].traffic_slots
        if allocated > capacity:
            raise DomainValidationError(
                f"Parent domain '{parent_id}' traffic slots exceeded: "
                f"children={allocated} > capacity={capacity}"
            )
        slot_util[parent_id] = round(allocated / float(capacity), 4)

    # Kahn-style BFS from roots to compute topological order and layer depths.
    topo_order: list[str] = []
    depths: dict[str, int] = {}
    queue: deque[tuple[str, int]] = deque((r, 0) for r in sorted(roots))
    while queue:
        cur, depth = queue.popleft()
        topo_order.append(cur)
        depths[cur] = depth
        for child_id in sorted(children[cur]):
            queue.append((child_id, depth + 1))

    if len(topo_order) != len(by_id):
        missing = sorted(set(by_id) - set(topo_order))
        raise DomainValidationError(f"Unreachable domains detected: {', '.join(missing)}")

    digest_payload = [
        {
            "domain_id": did,
            "digest": compute_domain_digest(by_id[did]),
            "depth": depths[did],
        }
        for did in topo_order
    ]
    graph_digest = hashlib.sha256(
        json.dumps(digest_payload, separators=(",", ":"), sort_keys=True).encode("utf-8")
    ).hexdigest()[:24]

    return LayerTopology(
        roots=roots,
        topological_order=topo_order,
        depth_by_domain=depths,
        children_by_domain=children,
        slot_utilization_by_parent=slot_util,
        graph_digest=graph_digest,
    )
