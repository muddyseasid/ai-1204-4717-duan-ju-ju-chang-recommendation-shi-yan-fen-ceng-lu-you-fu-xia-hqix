"""Public data contracts for experiment rollout dockets, receipts, and propagation auditing."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class PropagationRecord:
    """Single cross-module version or killswitch propagation event read from SQLite."""

    seq: int
    source_module: str
    target_module: str
    domain_id: str
    from_version: int
    to_version: int
    event_kind: str
    detail: dict[str, Any]
    recorded_at: int

    @classmethod
    def from_store_row(cls, row: dict[str, Any]) -> "PropagationRecord":
        return cls(
            seq=int(row["seq"]),
            source_module=str(row["source_module"]),
            target_module=str(row["target_module"]),
            domain_id=str(row["domain_id"]),
            from_version=int(row["from_version"]),
            to_version=int(row["to_version"]),
            event_kind=str(row["event_kind"]),
            detail=dict(row.get("detail") or {}),
            recorded_at=int(row["recorded_at"]),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "seq": self.seq,
            "source_module": self.source_module,
            "target_module": self.target_module,
            "domain_id": self.domain_id,
            "from_version": self.from_version,
            "to_version": self.to_version,
            "event_kind": self.event_kind,
            "detail": dict(self.detail),
            "recorded_at": self.recorded_at,
        }


@dataclass(frozen=True)
class RolloutDocket:
    """Persisted approval or stop-loss docket binding domain version, killswitch, SRM, and verdict."""

    docket_id: str
    domain_id: str
    experiment_id: str
    decision: str
    domain_version: int
    killswitch_version: int
    srm_status: str
    eval_verdict: str
    audit_trail: dict[str, Any]
    receipt_hash: str
    created_at: int

    @classmethod
    def from_store_row(cls, row: dict[str, Any]) -> "RolloutDocket":
        return cls(
            docket_id=str(row["docket_id"]),
            domain_id=str(row["domain_id"]),
            experiment_id=str(row["experiment_id"]),
            decision=str(row["decision"]),
            domain_version=int(row["domain_version"]),
            killswitch_version=int(row["killswitch_version"]),
            srm_status=str(row["srm_status"]),
            eval_verdict=str(row["eval_verdict"]),
            audit_trail=dict(row.get("audit_trail") or {}),
            receipt_hash=str(row["receipt_hash"]),
            created_at=int(row["created_at"]),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "docket_id": self.docket_id,
            "domain_id": self.domain_id,
            "experiment_id": self.experiment_id,
            "decision": self.decision,
            "domain_version": self.domain_version,
            "killswitch_version": self.killswitch_version,
            "srm_status": self.srm_status,
            "eval_verdict": self.eval_verdict,
            "audit_trail": dict(self.audit_trail),
            "receipt_hash": self.receipt_hash,
            "created_at": self.created_at,
        }


@dataclass(frozen=True)
class DocketVerification:
    """Result of verifying a persisted rollout docket's tamper-evident receipt hash."""

    docket_id: str
    valid: bool
    expected_hash: str
    actual_hash: str
    message: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "docket_id": self.docket_id,
            "valid": self.valid,
            "expected_hash": self.expected_hash,
            "actual_hash": self.actual_hash,
            "message": self.message,
        }


@dataclass(frozen=True)
class RolloutGateReport:
    """End-to-end review bundle combining docket, verification, and cross-module propagation trail."""

    docket: RolloutDocket
    verification: DocketVerification
    propagation_trail: list[PropagationRecord] = field(default_factory=list)
    post_gate_sample_routes: list[dict[str, Any]] = field(default_factory=list)
    binge_report: dict[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "docket": self.docket.to_dict(),
            "verification": self.verification.to_dict(),
            "propagation_trail": [p.to_dict() for p in self.propagation_trail],
            "post_gate_sample_routes": list(self.post_gate_sample_routes),
            "binge_guard": self.binge_report,
        }
