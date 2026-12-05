"""Pure-stdlib ThreadingHTTPServer and testable request dispatcher for shortplay_ab_gate."""

from __future__ import annotations

import argparse
import json
import os
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import parse_qs, urlparse

from .audience_filter import (
    AudienceFilterService,
    ExperimentSchedule,
    ScheduleValidationError,
    ViewerProfile,
)
from .binge_guard import BingeGuardService
from .core.gate_store import GateStore, OptimisticLockConflict, load_policy_config
from .domain_partition import (
    DomainCycleError,
    DomainPartitionService,
    DomainSpec,
    DomainValidationError,
)
from .imbalance_probe import BucketObservation, ImbalanceProbeService
from .killswitch_engine import KillswitchService
from .rollout_docket import RolloutDocketService
from .salt_router import RoutingRequest, SaltRouterService
from .sequential_eval import SequentialEvalService, WatchRecord

ROUTE_TABLE: list[dict[str, str]] = [
    {"method": "GET", "path": "/healthz", "summary": "Service and SQLite WAL liveness check"},
    {"method": "GET", "path": "/routes", "summary": "List available JSON API endpoints"},
    {"method": "POST", "path": "/api/domains/publish", "summary": "Validate DAG and publish domains"},
    {"method": "POST", "path": "/api/schedules/register", "summary": "Register schedules and audit overlaps"},
    {"method": "POST", "path": "/api/route", "summary": "Deterministic salted routing (single or batch)"},
    {"method": "POST", "path": "/api/probe/srm", "summary": "Chi-square SRM and zero-pay slice probe"},
    {"method": "POST", "path": "/api/binge/analyze", "summary": "Binge-chain viewer-cluster dual-track SRM and cluster mSPRT report"},
    {"method": "POST", "path": "/api/eval/sequential", "summary": "PIT CUPED + Welford mSPRT evaluation"},
    {"method": "POST", "path": "/api/killswitch/evaluate", "summary": "Guardrail trip/reset with optimistic lock"},
    {"method": "GET", "path": "/api/dockets", "summary": "List persisted rollout/stop-loss dockets"},
    {"method": "POST", "path": "/api/dockets/issue", "summary": "Run full gate pipeline and issue docket"},
]


def dispatch_request(
    method: str,
    raw_path: str,
    body: dict[str, Any] | None,
    store: GateStore,
    policy: dict[str, Any] | None = None,
) -> tuple[int, dict[str, Any]]:
    """Pure HTTP request dispatcher returning (status_code, json_payload)."""
    parsed = urlparse(raw_path)
    path = parsed.path.rstrip("/") or "/"
    query = parse_qs(parsed.query)
    payload = body or {}
    cfg = policy if policy is not None else load_policy_config()

    try:
        if method == "GET" and path == "/healthz":
            return HTTPStatus.OK, {
                "status": "ok",
                "service": "shortplay_ab_gate",
                "db_mode": store.journal_mode(),
                "domains_loaded": len(store.list_domain_nodes()),
            }

        if method == "GET" and path == "/routes":
            return HTTPStatus.OK, {"service": "shortplay_ab_gate", "routes": ROUTE_TABLE}

        if method == "POST" and path == "/api/domains/publish":
            raw_domains = payload.get("domains") or []
            specs = [DomainSpec.from_dict(d) for d in raw_domains]
            expected_versions = payload.get("expected_versions")
            receipt = DomainPartitionService(store).publish_topology(
                specs,
                expected_versions=expected_versions,
                now_ts=payload.get("now_ts"),
            )
            return HTTPStatus.OK, receipt.to_dict()

        if method == "POST" and path == "/api/schedules/register":
            raw_scheds = payload.get("schedules") or []
            scheds = [ExperimentSchedule.from_dict(s) for s in raw_scheds]
            audits = AudienceFilterService(store, policy=cfg).register_schedules(
                scheds,
                require_existing_domain=bool(payload.get("require_existing_domain", True)),
            )
            return HTTPStatus.OK, {"audits": {k: v.to_dict() for k, v in audits.items()}}

        if method == "POST" and path == "/api/route":
            router = SaltRouterService(store, policy=cfg)
            use_cache = bool(payload.get("use_cache", True))
            if "requests" in payload:
                reqs = [RoutingRequest.from_dict(r) for r in payload["requests"]]
                report = router.route_batch(reqs, use_cache=use_cache)
                return HTTPStatus.OK, report.to_dict()
            req = RoutingRequest.from_dict(payload)
            outcome = router.route_session(req, use_cache=use_cache)
            return HTTPStatus.OK, outcome.to_dict()

        if method == "POST" and path == "/api/probe/srm":
            probe = ImbalanceProbeService(store, policy=cfg)
            exp_id = str(payload["experiment_id"])
            if payload.get("binge_aware") and (
                payload.get("watch_events") is not None
                or payload.get("records") is not None
                or payload.get("start_ts") is not None
            ):
                # M8 viewer-cluster dual-track probe at the familiar SRM endpoint.
                binge = BingeGuardService(store, policy=cfg)
                binge_payload = dict(payload)
                if "launch_ts" not in binge_payload and "start_ts" in payload:
                    binge_payload["launch_ts"] = int(payload["start_ts"])
                    binge_payload["eval_end_ts"] = int(payload["end_ts"])
                if payload.get("watch_events") is not None or payload.get("records") is not None:
                    res = binge.analyze_payload(binge_payload).probe
                else:
                    res = binge.analyze_from_store(
                        exp_id,
                        launch_ts=int(binge_payload["launch_ts"]),
                        eval_end_ts=int(binge_payload["eval_end_ts"]),
                        expected_weights=payload.get("expected_weights"),
                    ).probe
                return HTTPStatus.OK, res.to_dict()
            if "observations" in payload:
                obs = [BucketObservation.from_dict(o) for o in payload["observations"]]
                res = probe.probe_observations(
                    exp_id,
                    obs,
                    expected_weights=dict(payload["expected_weights"]),
                )
            else:
                res = probe.probe_from_watch_events(
                    exp_id,
                    start_ts=int(payload["start_ts"]),
                    end_ts=int(payload["end_ts"]),
                    expected_weights=payload.get("expected_weights"),
                )
            return HTTPStatus.OK, res.to_dict()

        if method == "POST" and path == "/api/binge/analyze":
            binge = BingeGuardService(store, policy=cfg)
            if payload.get("watch_events") is not None or payload.get("records") is not None:
                report = binge.analyze_payload(payload)
            else:
                report = binge.analyze_from_store(
                    str(payload["experiment_id"]),
                    launch_ts=int(payload["launch_ts"]),
                    eval_end_ts=int(payload["eval_end_ts"]),
                    treatment_variant=payload.get("treatment_variant"),
                    expected_weights=payload.get("expected_weights"),
                )
            return HTTPStatus.OK, report.to_dict()

        if method == "POST" and path == "/api/eval/sequential":
            eval_svc = SequentialEvalService(store, policy=cfg)
            exp_id = str(payload["experiment_id"])
            if payload.get("binge_aware"):
                # M8 viewer-cluster capped mSPRT band; response keeps the
                # SequentialVerdict JSON shape (sample_count is distinct viewers).
                binge = BingeGuardService(store, policy=cfg)
                if "watch_events" in payload:
                    eval_svc.ingest_watch_logs(list(payload["watch_events"]))
                if payload.get("watch_events") is not None or payload.get("records") is not None:
                    verdict = binge.analyze_payload(payload).verdict
                else:
                    verdict = binge.analyze_from_store(
                        exp_id,
                        launch_ts=int(payload["launch_ts"]),
                        eval_end_ts=int(payload["eval_end_ts"]),
                        treatment_variant=payload.get("treatment_variant"),
                    ).verdict
                return HTTPStatus.OK, verdict.to_dict()
            if "watch_events" in payload:
                eval_svc.ingest_watch_logs(list(payload["watch_events"]))
            if "records" in payload:
                records = [WatchRecord.from_dict(r) for r in payload["records"]]
                verdict = eval_svc.evaluate_records(
                    exp_id,
                    records,
                    launch_ts=int(payload["launch_ts"]),
                    eval_end_ts=int(payload["eval_end_ts"]),
                    treatment_variant=str(payload["treatment_variant"]),
                )
            else:
                verdict = eval_svc.evaluate_experiment(
                    exp_id,
                    launch_ts=int(payload["launch_ts"]),
                    eval_end_ts=int(payload["eval_end_ts"]),
                    treatment_variant=payload.get("treatment_variant"),
                )
            return HTTPStatus.OK, verdict.to_dict()

        if method == "POST" and path == "/api/killswitch/evaluate":
            ks_svc = KillswitchService(store, policy=cfg)
            domain_id = str(payload["domain_id"])
            action = str(payload.get("action", "status"))
            if action == "status":
                return HTTPStatus.OK, ks_svc.get_state(domain_id).to_dict()
            if action == "trip":
                dec = ks_svc.trip_manual(
                    domain_id,
                    blocked_variants=list(payload.get("blocked_variants") or ["*"]),
                    reason_code=str(payload.get("reason_code", "MANUAL_STOP_LOSS")),
                    expected_version=int(payload["expected_version"]),
                    operator=str(payload.get("operator", "api_operator")),
                )
                return HTTPStatus.OK, dec.to_dict()
            if action == "reset":
                st = ks_svc.reset_killswitch(
                    domain_id,
                    expected_version=int(payload["expected_version"]),
                    operator=str(payload.get("operator", "api_operator")),
                )
                return HTTPStatus.OK, st.to_dict()
            return HTTPStatus.BAD_REQUEST, {"error": f"Unsupported killswitch action: {action}"}

        if method == "GET" and path == "/api/dockets":
            domain_filter = query.get("domain_id", [None])[0]
            dockets = RolloutDocketService(store, policy=cfg).list_dockets(domain_id=domain_filter)
            return HTTPStatus.OK, {"dockets": [d.to_dict() for d in dockets]}

        if method == "POST" and path == "/api/dockets/issue":
            dk_svc = RolloutDocketService(store, policy=cfg)
            if "watch_events" in payload:
                dk_svc.evaluator.ingest_watch_logs(list(payload["watch_events"]))
            sample_viewers = [
                ViewerProfile.from_dict(v) for v in (payload.get("sample_viewers") or [])
            ]
            report = dk_svc.evaluate_and_issue_docket(
                domain_id=str(payload["domain_id"]),
                experiment_id=str(payload["experiment_id"]),
                launch_ts=int(payload["launch_ts"]),
                eval_end_ts=int(payload["eval_end_ts"]),
                sample_viewers=sample_viewers,
                now_ts=payload.get("now_ts"),
            )
            return HTTPStatus.OK, report.to_dict()

        return HTTPStatus.NOT_FOUND, {"error": f"Route not found: {method} {path}"}

    except DomainCycleError as exc:
        return HTTPStatus.UNPROCESSABLE_ENTITY, {
            "error_code": "DOMAIN_CYCLE",
            "cycle_path": exc.cycle_path,
            "error": str(exc),
        }
    except OptimisticLockConflict as exc:
        return HTTPStatus.CONFLICT, {
            "error_code": "OPTIMISTIC_LOCK_CONFLICT",
            "expected_version": exc.expected,
            "actual_version": exc.actual,
            "error": str(exc),
        }
    except (DomainValidationError, ScheduleValidationError, KeyError, ValueError) as exc:
        return HTTPStatus.BAD_REQUEST, {"error_code": "VALIDATION_ERROR", "error": str(exc)}


def make_handler(store: GateStore, policy: dict[str, Any]) -> type[BaseHTTPRequestHandler]:
    class GateRequestHandler(BaseHTTPRequestHandler):
        def _send_json(self, code: int, data: dict[str, Any]) -> None:
            raw = json.dumps(data, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self) -> None:  # noqa: N802
            code, data = dispatch_request("GET", self.path, None, store, policy)
            self._send_json(code, data)

        def do_POST(self) -> None:  # noqa: N802
            length = int(self.headers.get("Content-Length", "0"))
            raw_body = self.rfile.read(length) if length > 0 else b"{}"
            try:
                parsed = json.loads(raw_body.decode("utf-8")) if raw_body else {}
            except json.JSONDecodeError as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": f"Invalid JSON: {exc}"})
                return
            code, data = dispatch_request("POST", self.path, parsed, store, policy)
            self._send_json(code, data)

        def log_message(self, fmt: str, *args: Any) -> None:
            return

    return GateRequestHandler


def create_server(
    host: str,
    port: int,
    db_path: str,
    policy_path: str | None = None,
) -> tuple[ThreadingHTTPServer, GateStore]:
    store = GateStore(db_path)
    policy = load_policy_config(policy_path)
    server = ThreadingHTTPServer((host, port), make_handler(store, policy))
    return server, store


def main() -> None:
    parser = argparse.ArgumentParser(description="shortplay_ab_gate HTTP JSON server")
    parser.add_argument("--host", default="0.0.0.0")
    parser.add_argument("--port", type=int, default=int(os.environ.get("GATE_PORT", "8000")))
    parser.add_argument(
        "--db", default=os.environ.get("GATE_DB_PATH", "data/shortplay_gate.sqlite3")
    )
    parser.add_argument("--policy", default=os.environ.get("GATE_POLICY_PATH"))
    args = parser.parse_args()

    server, store = create_server(args.host, args.port, args.db, args.policy)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
        store.close()


if __name__ == "__main__":
    main()
