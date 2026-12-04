"""End-to-end integration tests: CLI, HTTP dispatcher, SQLite WAL persistence, and anti-naive proofs."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from shortplay_ab_gate.audience_filter import ViewerProfile
from shortplay_ab_gate.cli import run_degraded_scenario, run_demo_scenario
from shortplay_ab_gate.core.gate_store import GateStore
from shortplay_ab_gate.rollout_docket import RolloutDocketService
from shortplay_ab_gate.salt_router import RoutingRequest
from shortplay_ab_gate.sequential_eval import SequentialEvalService
from shortplay_ab_gate.server import dispatch_request


def _sample_dir() -> Path:
    return Path(__file__).resolve().parents[1] / "sample_data"


class TestEndToEndPipeline(unittest.TestCase):
    def test_cli_demo_scenario_runs_cleanly_end_to_end(self) -> None:
        result = run_demo_scenario(":memory:")
        self.assertEqual(result["mode"], "demo")
        self.assertEqual(result["healthy_docket"]["decision"], "APPROVE_RAMP")
        self.assertTrue(result["healthy_verification"]["valid"])
        self.assertEqual(result["regression_docket"]["decision"], "STOP_LOSS_TRIPPED")
        self.assertGreater(result["regression_propagation_count"], 0)
        for route in result["regression_post_routes"]:
            self.assertEqual(route["variant"], "control")

    def test_cli_degraded_scenario_handles_dirty_data_gracefully(self) -> None:
        result = run_degraded_scenario(":memory:")
        self.assertTrue(result["cycle_detection"]["detected"])
        self.assertGreaterEqual(len(result["cycle_detection"]["cycle_path"]), 4)
        self.assertEqual(len(result["overlap_audit"]["overlaps"]), 1)
        self.assertEqual(result["empty_exposure_probe"]["status_code"], "EMPTY_EXPOSURE_SLICE")
        self.assertEqual(result["zero_pay_probe"]["status_code"], "ZERO_PAY_SLICE")
        self.assertTrue(result["pit_baseline_invariant"])
        self.assertTrue(result["stale_optimistic_lock_rejected"])
        self.assertEqual(result["stale_cache_outcome"]["cache_status"], "STALE_RECOMPUTED")

    def test_http_dispatch_full_lifecycle_with_sqlite_wal_file(self) -> None:
        baseline = json.loads((_sample_dir() / "theater_domains_baseline.json").read_text(encoding="utf-8"))
        normal = json.loads((_sample_dir() / "watch_sessions_normal.json").read_text(encoding="utf-8"))
        with tempfile.TemporaryDirectory() as tmpdir:
            db_file = Path(tmpdir) / "gate_e2e.sqlite3"
            store = GateStore(db_file)
            try:
                self.assertEqual(store.journal_mode(), "wal")

                code, health = dispatch_request("GET", "/healthz", None, store)
                self.assertEqual(code, 200)
                self.assertEqual(health["db_mode"], "wal")

                code, routes = dispatch_request("GET", "/routes", None, store)
                self.assertEqual(code, 200)
                self.assertGreaterEqual(len(routes["routes"]), 8)

                code, pub = dispatch_request(
                    "POST", "/api/domains/publish", {"domains": baseline["domains"]}, store
                )
                self.assertEqual(code, 200)
                self.assertIn("feed_rank_domain", pub["published_domains"])

                code, reg = dispatch_request(
                    "POST", "/api/schedules/register", {"schedules": baseline["schedules"]}, store
                )
                self.assertEqual(code, 200)
                self.assertEqual(reg["audits"]["feed_rank_domain"]["overlaps"], [])

                code, routed = dispatch_request(
                    "POST",
                    "/api/route",
                    {
                        "session_id": "http_s1",
                        "domain_id": "feed_rank_domain",
                        "viewer": normal["viewers"][0],
                        "event_ts": 1760005000,
                    },
                    store,
                )
                self.assertEqual(code, 200)
                self.assertEqual(routed["experiment_id"], "exp_feed_rank_v2")

                code, issued = dispatch_request(
                    "POST",
                    "/api/dockets/issue",
                    {
                        "domain_id": normal["domain_id"],
                        "experiment_id": normal["experiment_id"],
                        "launch_ts": normal["launch_ts"],
                        "eval_end_ts": normal["eval_end_ts"],
                        "watch_events": normal["watch_events"],
                        "sample_viewers": normal["viewers"][:2],
                    },
                    store,
                )
                self.assertEqual(code, 200)
                self.assertEqual(issued["docket"]["decision"], "APPROVE_RAMP")

                code, listed = dispatch_request("GET", "/api/dockets?domain_id=feed_rank_domain", None, store)
                self.assertEqual(code, 200)
                self.assertEqual(len(listed["dockets"]), 1)

                # Verify HTTP 409 on stale killswitch optimistic lock.
                code, ks_err = dispatch_request(
                    "POST",
                    "/api/killswitch/evaluate",
                    {
                        "domain_id": "feed_rank_domain",
                        "action": "trip",
                        "expected_version": 99,
                    },
                    store,
                )
                self.assertEqual(code, 409)
                self.assertEqual(ks_err["error_code"], "OPTIMISTIC_LOCK_CONFLICT")
            finally:
                store.close()

    def test_cross_module_version_propagation_persists_across_reopen(self) -> None:
        baseline = json.loads((_sample_dir() / "theater_domains_baseline.json").read_text(encoding="utf-8"))
        reg = json.loads((_sample_dir() / "bounce_regression_pack.json").read_text(encoding="utf-8"))
        with tempfile.TemporaryDirectory() as tmpdir:
            db_file = Path(tmpdir) / "persist.sqlite3"
            store1 = GateStore(db_file)
            svc1 = RolloutDocketService(store1)
            from shortplay_ab_gate.audience_filter import ExperimentSchedule
            from shortplay_ab_gate.domain_partition import DomainSpec

            svc1.domains.publish_topology([DomainSpec.from_dict(d) for d in baseline["domains"]], now_ts=1759990000)
            svc1.audience.register_schedules([ExperimentSchedule.from_dict(s) for s in baseline["schedules"]])
            svc1.evaluator.ingest_watch_logs(reg["watch_events"])

            # Warm routing cache before killswitch trips.
            viewer = ViewerProfile("cs_persist_1", tier="free", cohort="new_7d")
            req = RoutingRequest("persist_sess", "hook_coldstart_domain", viewer, 1760010000)
            svc1.router.route_session(req, use_cache=True)

            report = svc1.evaluate_and_issue_docket(
                domain_id="hook_coldstart_domain",
                experiment_id="exp_coldstart_hook_v1",
                launch_ts=int(reg["launch_ts"]),
                eval_end_ts=int(reg["eval_end_ts"]),
                now_ts=1760040000,
            )
            self.assertEqual(report.docket.decision, "STOP_LOSS_TRIPPED")
            store1.close()

            # Reopen fresh store instance -> killswitch block and docket must persist.
            store2 = GateStore(db_file)
            try:
                svc2 = RolloutDocketService(store2)
                after = svc2.router.route_session(req, use_cache=True)
                self.assertEqual(after.variant, "control")
                self.assertEqual(after.killswitch_version, 1)
                self.assertEqual(len(svc2.list_dockets("hook_coldstart_domain")), 1)
            finally:
                store2.close()

    def test_anti_naive_variance_counterexample(self) -> None:
        """Prove naive sum-of-squares formula fails on 1e9 offset while Welford stays exact."""
        offset = 1e9
        sample = [offset + 0.0, offset + 1.0, offset + 2.0, offset + 3.0]
        # Naive one-pass sum(x^2) - (sum(x)^2)/n suffers catastrophic cancellation in float64.
        n = len(sample)
        naive_var = (sum(x * x for x in sample) - (sum(sample) ** 2) / n) / (n - 1)
        store = GateStore(":memory:")
        try:
            welford = SequentialEvalService(store).compute_moments(sample)
            true_var = 5.0 / 3.0
            self.assertAlmostEqual(welford.variance, true_var, places=6)
            self.assertGreater(abs(naive_var - true_var), 1.0)
        finally:
            store.close()


if __name__ == "__main__":
    unittest.main()
