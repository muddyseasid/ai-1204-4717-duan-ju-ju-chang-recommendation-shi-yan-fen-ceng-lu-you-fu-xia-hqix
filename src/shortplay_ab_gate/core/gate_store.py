"""SQLite WAL state repository shared across domain, routing, evaluation, and killswitch modules."""

from __future__ import annotations

import json
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any


class OptimisticLockConflict(RuntimeError):
    """Raised when a stale version attempts to overwrite a newer persisted record."""

    def __init__(self, entity_type: str, entity_id: str, expected: int, actual: int) -> None:
        self.entity_type = entity_type
        self.entity_id = entity_id
        self.expected = expected
        self.actual = actual
        super().__init__(
            f"Optimistic lock conflict on {entity_type}:{entity_id} "
            f"(expected_version={expected}, actual_version={actual})"
        )


DEFAULT_POLICY: dict[str, Any] = {
    "total_traffic_slots": 10000,
    "srm_alpha": 0.001,
    "min_srm_exposures": 20,
    "sequential_alpha": 0.05,
    "msprt_tau_sq": 0.015,
    "min_sequential_samples_per_arm": 10,
    "max_bounce_lift": 0.05,
    "hard_bounce_ceiling": 0.48,
    "max_completion_drop": -0.06,
    "fallback_variant": "control",
    "allowed_tiers": ["free", "trial", "vip_silver", "vip_gold"],
    "allowed_cohorts": ["new_7d", "returning", "dormant"],
    # M8 binge_guard: viewer-cluster sampling unit and tail-resistant depth weights.
    "binge_aware_gate": True,
    "binge_episode_cap": 8,
    "heavy_viewer_episodes": 20,
    "depth_shift_ratio": 1.25,
    "min_viewers_per_arm": 10,
    "min_srm_viewers_total": 20,
    "min_srm_record_rows": 20,
}


def load_policy_config(policy_path: str | Path | None = None) -> dict[str, Any]:
    """Load runtime guardrail policy JSON, falling back to safe defaults."""
    merged = dict(DEFAULT_POLICY)
    if policy_path is None:
        candidate = Path(__file__).resolve().parents[3] / "configs" / "gate_policy.json"
    else:
        candidate = Path(policy_path)
    if candidate.is_file():
        loaded = json.loads(candidate.read_text(encoding="utf-8"))
        if isinstance(loaded, dict):
            merged.update(loaded)
    return merged


SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS domain_nodes (
    domain_id TEXT PRIMARY KEY,
    parent_domain_id TEXT,
    layer_name TEXT NOT NULL,
    traffic_slots INTEGER NOT NULL,
    salt TEXT NOT NULL,
    config_digest TEXT NOT NULL,
    lock_version INTEGER NOT NULL DEFAULT 1,
    status TEXT NOT NULL DEFAULT 'ACTIVE',
    updated_at INTEGER NOT NULL,
    metadata_json TEXT NOT NULL DEFAULT '{}'
);

CREATE TABLE IF NOT EXISTS experiment_schedules (
    experiment_id TEXT PRIMARY KEY,
    domain_id TEXT NOT NULL,
    treatment_weights_json TEXT NOT NULL,
    target_tiers_json TEXT NOT NULL,
    target_cohorts_json TEXT NOT NULL,
    start_ts INTEGER NOT NULL,
    end_ts INTEGER NOT NULL,
    salt TEXT NOT NULL,
    lock_version INTEGER NOT NULL DEFAULT 1,
    status TEXT NOT NULL DEFAULT 'ACTIVE',
    conflict_flag INTEGER NOT NULL DEFAULT 0,
    conflict_reason TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS killswitch_states (
    domain_id TEXT PRIMARY KEY,
    tripped INTEGER NOT NULL DEFAULT 0,
    blocked_variants_json TEXT NOT NULL DEFAULT '[]',
    reason_code TEXT NOT NULL DEFAULT 'NONE',
    trigger_metric TEXT NOT NULL DEFAULT '',
    observed_value REAL NOT NULL DEFAULT 0.0,
    threshold_value REAL NOT NULL DEFAULT 0.0,
    lock_version INTEGER NOT NULL DEFAULT 1,
    tripped_at INTEGER NOT NULL DEFAULT 0,
    operator TEXT NOT NULL DEFAULT 'auto_guardrail'
);

CREATE TABLE IF NOT EXISTS routing_cache (
    cache_key TEXT PRIMARY KEY,
    session_id TEXT NOT NULL,
    domain_id TEXT NOT NULL,
    domain_digest TEXT NOT NULL,
    salt_digest TEXT NOT NULL,
    killswitch_version INTEGER NOT NULL,
    assigned_experiment_id TEXT NOT NULL,
    assigned_variant TEXT NOT NULL,
    bucket_slot INTEGER NOT NULL,
    cached_at INTEGER NOT NULL,
    payload_json TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_routing_cache_domain
ON routing_cache (domain_id);

CREATE TABLE IF NOT EXISTS watch_events (
    event_id TEXT PRIMARY KEY,
    viewer_id TEXT NOT NULL,
    experiment_id TEXT NOT NULL,
    variant TEXT NOT NULL,
    drama_id TEXT NOT NULL,
    episode_no INTEGER NOT NULL,
    event_ts INTEGER NOT NULL,
    watch_seconds REAL NOT NULL,
    duration_seconds REAL NOT NULL,
    bounced INTEGER NOT NULL,
    paid_cents INTEGER NOT NULL DEFAULT 0
);

CREATE INDEX IF NOT EXISTS idx_watch_events_exp_ts
ON watch_events (experiment_id, event_ts);

CREATE TABLE IF NOT EXISTS rollout_dockets (
    docket_id TEXT PRIMARY KEY,
    domain_id TEXT NOT NULL,
    experiment_id TEXT NOT NULL,
    decision TEXT NOT NULL,
    domain_version INTEGER NOT NULL,
    killswitch_version INTEGER NOT NULL,
    srm_status TEXT NOT NULL,
    eval_verdict TEXT NOT NULL,
    audit_trail_json TEXT NOT NULL,
    receipt_hash TEXT NOT NULL,
    created_at INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS version_propagation_log (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    source_module TEXT NOT NULL,
    target_module TEXT NOT NULL,
    domain_id TEXT NOT NULL,
    from_version INTEGER NOT NULL,
    to_version INTEGER NOT NULL,
    event_kind TEXT NOT NULL,
    detail_json TEXT NOT NULL,
    recorded_at INTEGER NOT NULL
);
"""


class GateStore:
    """Thread-safe SQLite WAL store for experiment graphs, routing cache, and killswitches."""

    def __init__(self, db_path: str | Path = ":memory:") -> None:
        self.db_path = str(db_path)
        self._lock = threading.RLock()
        if self.db_path != ":memory:":
            Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(self.db_path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._configure_pragmas()
        self._init_schema()

    def _configure_pragmas(self) -> None:
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL;")
            self._conn.execute("PRAGMA synchronous=NORMAL;")
            self._conn.execute("PRAGMA foreign_keys=ON;")
            self._conn.execute("PRAGMA busy_timeout=5000;")

    def _init_schema(self) -> None:
        with self._lock:
            self._conn.executescript(SCHEMA_SQL)
            self._conn.commit()

    def journal_mode(self) -> str:
        with self._lock:
            row = self._conn.execute("PRAGMA journal_mode;").fetchone()
            return str(row[0]).lower() if row else "unknown"

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def upsert_domain_node(
        self,
        *,
        domain_id: str,
        parent_domain_id: str | None,
        layer_name: str,
        traffic_slots: int,
        salt: str,
        config_digest: str,
        expected_version: int | None,
        status: str = "ACTIVE",
        metadata: dict[str, Any] | None = None,
        now_ts: int | None = None,
    ) -> tuple[int, int]:
        ts = int(now_ts if now_ts is not None else time.time())
        meta_json = json.dumps(metadata or {}, sort_keys=True, ensure_ascii=False)
        with self._lock:
            existing = self._conn.execute(
                "SELECT lock_version FROM domain_nodes WHERE domain_id = ?",
                (domain_id,),
            ).fetchone()
            if existing is None:
                if expected_version is not None and expected_version != 0:
                    raise OptimisticLockConflict("domain_node", domain_id, expected_version, 0)
                new_version = 1
                self._conn.execute(
                    """
                    INSERT INTO domain_nodes (
                        domain_id, parent_domain_id, layer_name, traffic_slots,
                        salt, config_digest, lock_version, status, updated_at, metadata_json
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        domain_id,
                        parent_domain_id,
                        layer_name,
                        int(traffic_slots),
                        salt,
                        config_digest,
                        new_version,
                        status,
                        ts,
                        meta_json,
                    ),
                )
                self._conn.commit()
                return 0, new_version

            current_version = int(existing["lock_version"])
            if expected_version is None or expected_version != current_version:
                raise OptimisticLockConflict(
                    "domain_node",
                    domain_id,
                    -1 if expected_version is None else expected_version,
                    current_version,
                )
            new_version = current_version + 1
            cur = self._conn.execute(
                """
                UPDATE domain_nodes
                SET parent_domain_id = ?,
                    layer_name = ?,
                    traffic_slots = ?,
                    salt = ?,
                    config_digest = ?,
                    lock_version = ?,
                    status = ?,
                    updated_at = ?,
                    metadata_json = ?
                WHERE domain_id = ? AND lock_version = ?
                """,
                (
                    parent_domain_id,
                    layer_name,
                    int(traffic_slots),
                    salt,
                    config_digest,
                    new_version,
                    status,
                    ts,
                    meta_json,
                    domain_id,
                    current_version,
                ),
            )
            if cur.rowcount != 1:
                self._conn.rollback()
                raise OptimisticLockConflict("domain_node", domain_id, expected_version, current_version)
            self._conn.commit()
            return current_version, new_version

    def get_domain_node(self, domain_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM domain_nodes WHERE domain_id = ?",
                (domain_id,),
            ).fetchone()
            return self._row_to_domain(row) if row else None

    def list_domain_nodes(self) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM domain_nodes ORDER BY domain_id ASC"
            ).fetchall()
            return [self._row_to_domain(r) for r in rows]

    @staticmethod
    def _row_to_domain(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "domain_id": row["domain_id"],
            "parent_domain_id": row["parent_domain_id"],
            "layer_name": row["layer_name"],
            "traffic_slots": int(row["traffic_slots"]),
            "salt": row["salt"],
            "config_digest": row["config_digest"],
            "lock_version": int(row["lock_version"]),
            "status": row["status"],
            "updated_at": int(row["updated_at"]),
            "metadata": json.loads(row["metadata_json"]),
        }

    def upsert_schedule(
        self,
        *,
        experiment_id: str,
        domain_id: str,
        treatment_weights: dict[str, float],
        target_tiers: list[str],
        target_cohorts: list[str],
        start_ts: int,
        end_ts: int,
        salt: str,
        status: str = "ACTIVE",
        conflict_flag: bool = False,
        conflict_reason: str = "",
    ) -> int:
        with self._lock:
            existing = self._conn.execute(
                "SELECT lock_version FROM experiment_schedules WHERE experiment_id = ?",
                (experiment_id,),
            ).fetchone()
            new_version = 1 if existing is None else int(existing["lock_version"]) + 1
            self._conn.execute(
                """
                INSERT INTO experiment_schedules (
                    experiment_id, domain_id, treatment_weights_json,
                    target_tiers_json, target_cohorts_json,
                    start_ts, end_ts, salt, lock_version, status,
                    conflict_flag, conflict_reason
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(experiment_id) DO UPDATE SET
                    domain_id = excluded.domain_id,
                    treatment_weights_json = excluded.treatment_weights_json,
                    target_tiers_json = excluded.target_tiers_json,
                    target_cohorts_json = excluded.target_cohorts_json,
                    start_ts = excluded.start_ts,
                    end_ts = excluded.end_ts,
                    salt = excluded.salt,
                    lock_version = excluded.lock_version,
                    status = excluded.status,
                    conflict_flag = excluded.conflict_flag,
                    conflict_reason = excluded.conflict_reason
                """,
                (
                    experiment_id,
                    domain_id,
                    json.dumps(treatment_weights, sort_keys=True),
                    json.dumps(list(target_tiers)),
                    json.dumps(list(target_cohorts)),
                    int(start_ts),
                    int(end_ts),
                    salt,
                    new_version,
                    status,
                    1 if conflict_flag else 0,
                    conflict_reason,
                ),
            )
            self._conn.commit()
            return new_version

    def update_schedule_conflict(
        self,
        experiment_id: str,
        conflict_flag: bool,
        conflict_reason: str,
        status: str | None = None,
    ) -> None:
        with self._lock:
            if status is not None:
                self._conn.execute(
                    """
                    UPDATE experiment_schedules
                    SET conflict_flag = ?, conflict_reason = ?, status = ?
                    WHERE experiment_id = ?
                    """,
                    (1 if conflict_flag else 0, conflict_reason, status, experiment_id),
                )
            else:
                self._conn.execute(
                    """
                    UPDATE experiment_schedules
                    SET conflict_flag = ?, conflict_reason = ?
                    WHERE experiment_id = ?
                    """,
                    (1 if conflict_flag else 0, conflict_reason, experiment_id),
                )
            self._conn.commit()

    def list_schedules(self, domain_id: str | None = None) -> list[dict[str, Any]]:
        with self._lock:
            if domain_id is None:
                rows = self._conn.execute(
                    "SELECT * FROM experiment_schedules ORDER BY start_ts ASC, experiment_id ASC"
                ).fetchall()
            else:
                rows = self._conn.execute(
                    """
                    SELECT * FROM experiment_schedules
                    WHERE domain_id = ?
                    ORDER BY start_ts ASC, experiment_id ASC
                    """,
                    (domain_id,),
                ).fetchall()
            return [self._row_to_schedule(r) for r in rows]

    def get_schedule(self, experiment_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM experiment_schedules WHERE experiment_id = ?",
                (experiment_id,),
            ).fetchone()
            return self._row_to_schedule(row) if row else None

    @staticmethod
    def _row_to_schedule(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "experiment_id": row["experiment_id"],
            "domain_id": row["domain_id"],
            "treatment_weights": json.loads(row["treatment_weights_json"]),
            "target_tiers": json.loads(row["target_tiers_json"]),
            "target_cohorts": json.loads(row["target_cohorts_json"]),
            "start_ts": int(row["start_ts"]),
            "end_ts": int(row["end_ts"]),
            "salt": row["salt"],
            "lock_version": int(row["lock_version"]),
            "status": row["status"],
            "conflict_flag": bool(row["conflict_flag"]),
            "conflict_reason": row["conflict_reason"],
        }

    def get_killswitch(self, domain_id: str) -> dict[str, Any]:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM killswitch_states WHERE domain_id = ?",
                (domain_id,),
            ).fetchone()
            if row is None:
                return {
                    "domain_id": domain_id,
                    "tripped": False,
                    "blocked_variants": [],
                    "reason_code": "NONE",
                    "trigger_metric": "",
                    "observed_value": 0.0,
                    "threshold_value": 0.0,
                    "lock_version": 0,
                    "tripped_at": 0,
                    "operator": "none",
                }
            return {
                "domain_id": row["domain_id"],
                "tripped": bool(row["tripped"]),
                "blocked_variants": json.loads(row["blocked_variants_json"]),
                "reason_code": row["reason_code"],
                "trigger_metric": row["trigger_metric"],
                "observed_value": float(row["observed_value"]),
                "threshold_value": float(row["threshold_value"]),
                "lock_version": int(row["lock_version"]),
                "tripped_at": int(row["tripped_at"]),
                "operator": row["operator"],
            }

    def save_killswitch_with_lock(
        self,
        *,
        domain_id: str,
        tripped: bool,
        blocked_variants: list[str],
        reason_code: str,
        trigger_metric: str,
        observed_value: float,
        threshold_value: float,
        expected_version: int,
        operator: str = "auto_guardrail",
        now_ts: int | None = None,
    ) -> tuple[int, int]:
        ts = int(now_ts if now_ts is not None else time.time())
        blocked_json = json.dumps(sorted(set(blocked_variants)))
        with self._lock:
            row = self._conn.execute(
                "SELECT lock_version FROM killswitch_states WHERE domain_id = ?",
                (domain_id,),
            ).fetchone()
            if row is None:
                if expected_version != 0:
                    raise OptimisticLockConflict("killswitch", domain_id, expected_version, 0)
                new_version = 1
                self._conn.execute(
                    """
                    INSERT INTO killswitch_states (
                        domain_id, tripped, blocked_variants_json, reason_code,
                        trigger_metric, observed_value, threshold_value,
                        lock_version, tripped_at, operator
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        domain_id,
                        1 if tripped else 0,
                        blocked_json,
                        reason_code,
                        trigger_metric,
                        float(observed_value),
                        float(threshold_value),
                        new_version,
                        ts if tripped else 0,
                        operator,
                    ),
                )
                self._conn.commit()
                return 0, new_version

            current_version = int(row["lock_version"])
            if expected_version != current_version:
                raise OptimisticLockConflict("killswitch", domain_id, expected_version, current_version)
            new_version = current_version + 1
            cur = self._conn.execute(
                """
                UPDATE killswitch_states
                SET tripped = ?,
                    blocked_variants_json = ?,
                    reason_code = ?,
                    trigger_metric = ?,
                    observed_value = ?,
                    threshold_value = ?,
                    lock_version = ?,
                    tripped_at = ?,
                    operator = ?
                WHERE domain_id = ? AND lock_version = ?
                """,
                (
                    1 if tripped else 0,
                    blocked_json,
                    reason_code,
                    trigger_metric,
                    float(observed_value),
                    float(threshold_value),
                    new_version,
                    ts if tripped else 0,
                    operator,
                    domain_id,
                    current_version,
                ),
            )
            if cur.rowcount != 1:
                self._conn.rollback()
                raise OptimisticLockConflict("killswitch", domain_id, expected_version, current_version)
            self._conn.commit()
            return current_version, new_version

    def get_routing_cache(self, session_id: str, domain_id: str) -> dict[str, Any] | None:
        cache_key = f"{session_id}|{domain_id}"
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM routing_cache WHERE cache_key = ?",
                (cache_key,),
            ).fetchone()
            if row is None:
                return None
            return {
                "cache_key": row["cache_key"],
                "session_id": row["session_id"],
                "domain_id": row["domain_id"],
                "domain_digest": row["domain_digest"],
                "salt_digest": row["salt_digest"],
                "killswitch_version": int(row["killswitch_version"]),
                "assigned_experiment_id": row["assigned_experiment_id"],
                "assigned_variant": row["assigned_variant"],
                "bucket_slot": int(row["bucket_slot"]),
                "cached_at": int(row["cached_at"]),
                "payload": json.loads(row["payload_json"]),
            }

    def put_routing_cache(
        self,
        *,
        session_id: str,
        domain_id: str,
        domain_digest: str,
        salt_digest: str,
        killswitch_version: int,
        assigned_experiment_id: str,
        assigned_variant: str,
        bucket_slot: int,
        payload: dict[str, Any],
        now_ts: int | None = None,
    ) -> None:
        cache_key = f"{session_id}|{domain_id}"
        ts = int(now_ts if now_ts is not None else time.time())
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO routing_cache (
                    cache_key, session_id, domain_id, domain_digest, salt_digest,
                    killswitch_version, assigned_experiment_id, assigned_variant,
                    bucket_slot, cached_at, payload_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(cache_key) DO UPDATE SET
                    domain_digest = excluded.domain_digest,
                    salt_digest = excluded.salt_digest,
                    killswitch_version = excluded.killswitch_version,
                    assigned_experiment_id = excluded.assigned_experiment_id,
                    assigned_variant = excluded.assigned_variant,
                    bucket_slot = excluded.bucket_slot,
                    cached_at = excluded.cached_at,
                    payload_json = excluded.payload_json
                """,
                (
                    cache_key,
                    session_id,
                    domain_id,
                    domain_digest,
                    salt_digest,
                    int(killswitch_version),
                    assigned_experiment_id,
                    assigned_variant,
                    int(bucket_slot),
                    ts,
                    json.dumps(payload, sort_keys=True, ensure_ascii=False),
                ),
            )
            self._conn.commit()

    def invalidate_routing_cache(self, domain_id: str) -> int:
        with self._lock:
            cur = self._conn.execute(
                "DELETE FROM routing_cache WHERE domain_id = ?",
                (domain_id,),
            )
            self._conn.commit()
            return int(cur.rowcount)

    def ingest_watch_events(self, events: list[dict[str, Any]]) -> int:
        with self._lock:
            inserted = 0
            for ev in events:
                self._conn.execute(
                    """
                    INSERT OR REPLACE INTO watch_events (
                        event_id, viewer_id, experiment_id, variant, drama_id,
                        episode_no, event_ts, watch_seconds, duration_seconds,
                        bounced, paid_cents
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        str(ev["event_id"]),
                        str(ev["viewer_id"]),
                        str(ev["experiment_id"]),
                        str(ev["variant"]),
                        str(ev.get("drama_id", "unknown_drama")),
                        int(ev.get("episode_no", 1)),
                        int(ev["event_ts"]),
                        float(ev["watch_seconds"]),
                        float(ev["duration_seconds"]),
                        int(ev.get("bounced", 0)),
                        int(ev.get("paid_cents", 0)),
                    ),
                )
                inserted += 1
            self._conn.commit()
            return inserted

    def query_watch_events(
        self,
        experiment_id: str,
        *,
        start_ts: int | None = None,
        end_ts: int | None = None,
    ) -> list[dict[str, Any]]:
        clauses = ["experiment_id = ?"]
        params: list[Any] = [experiment_id]
        if start_ts is not None:
            clauses.append("event_ts >= ?")
            params.append(int(start_ts))
        if end_ts is not None:
            clauses.append("event_ts < ?")
            params.append(int(end_ts))
        sql = (
            "SELECT * FROM watch_events WHERE "
            + " AND ".join(clauses)
            + " ORDER BY event_ts ASC, event_id ASC"
        )
        with self._lock:
            rows = self._conn.execute(sql, params).fetchall()
            return [
                {
                    "event_id": r["event_id"],
                    "viewer_id": r["viewer_id"],
                    "experiment_id": r["experiment_id"],
                    "variant": r["variant"],
                    "drama_id": r["drama_id"],
                    "episode_no": int(r["episode_no"]),
                    "event_ts": int(r["event_ts"]),
                    "watch_seconds": float(r["watch_seconds"]),
                    "duration_seconds": float(r["duration_seconds"]),
                    "bounced": int(r["bounced"]),
                    "paid_cents": int(r["paid_cents"]),
                }
                for r in rows
            ]

    def record_propagation(
        self,
        *,
        source_module: str,
        target_module: str,
        domain_id: str,
        from_version: int,
        to_version: int,
        event_kind: str,
        detail: dict[str, Any],
        now_ts: int | None = None,
    ) -> int:
        ts = int(now_ts if now_ts is not None else time.time())
        with self._lock:
            cur = self._conn.execute(
                """
                INSERT INTO version_propagation_log (
                    source_module, target_module, domain_id, from_version,
                    to_version, event_kind, detail_json, recorded_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    source_module,
                    target_module,
                    domain_id,
                    int(from_version),
                    int(to_version),
                    event_kind,
                    json.dumps(detail, sort_keys=True, ensure_ascii=False),
                    ts,
                ),
            )
            self._conn.commit()
            return int(cur.lastrowid or 0)

    def list_propagations(self, domain_id: str | None = None) -> list[dict[str, Any]]:
        with self._lock:
            if domain_id is None:
                rows = self._conn.execute(
                    "SELECT * FROM version_propagation_log ORDER BY seq ASC"
                ).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT * FROM version_propagation_log WHERE domain_id = ? ORDER BY seq ASC",
                    (domain_id,),
                ).fetchall()
            return [
                {
                    "seq": int(r["seq"]),
                    "source_module": r["source_module"],
                    "target_module": r["target_module"],
                    "domain_id": r["domain_id"],
                    "from_version": int(r["from_version"]),
                    "to_version": int(r["to_version"]),
                    "event_kind": r["event_kind"],
                    "detail": json.loads(r["detail_json"]),
                    "recorded_at": int(r["recorded_at"]),
                }
                for r in rows
            ]

    def save_rollout_docket(self, docket: dict[str, Any]) -> None:
        with self._lock:
            self._conn.execute(
                """
                INSERT OR REPLACE INTO rollout_dockets (
                    docket_id, domain_id, experiment_id, decision,
                    domain_version, killswitch_version, srm_status,
                    eval_verdict, audit_trail_json, receipt_hash, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    docket["docket_id"],
                    docket["domain_id"],
                    docket["experiment_id"],
                    docket["decision"],
                    int(docket["domain_version"]),
                    int(docket["killswitch_version"]),
                    docket["srm_status"],
                    docket["eval_verdict"],
                    json.dumps(docket["audit_trail"], sort_keys=True, ensure_ascii=False),
                    docket["receipt_hash"],
                    int(docket["created_at"]),
                ),
            )
            self._conn.commit()

    def list_rollout_dockets(self, domain_id: str | None = None) -> list[dict[str, Any]]:
        with self._lock:
            if domain_id is None:
                rows = self._conn.execute(
                    "SELECT * FROM rollout_dockets ORDER BY created_at ASC, docket_id ASC"
                ).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT * FROM rollout_dockets WHERE domain_id = ? ORDER BY created_at ASC, docket_id ASC",
                    (domain_id,),
                ).fetchall()
            return [
                {
                    "docket_id": r["docket_id"],
                    "domain_id": r["domain_id"],
                    "experiment_id": r["experiment_id"],
                    "decision": r["decision"],
                    "domain_version": int(r["domain_version"]),
                    "killswitch_version": int(r["killswitch_version"]),
                    "srm_status": r["srm_status"],
                    "eval_verdict": r["eval_verdict"],
                    "audit_trail": json.loads(r["audit_trail_json"]),
                    "receipt_hash": r["receipt_hash"],
                    "created_at": int(r["created_at"]),
                }
                for r in rows
            ]
