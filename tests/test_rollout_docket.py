"""Unit tests for M7 rollout_docket (approval/stop-loss dockets, receipts, propagation audit)."""

from __future__ import annotations

import json
import unittest
from pathlib import Path

from shortplay_ab_gate.audience_filter import ExperimentSchedule, ViewerProfile
from shortplay_ab_gate.core.gate_store import GateStore
from shortplay_ab_gate.domain_partition import DomainSpec
from shortplay_ab_gate.rollout_docket import RolloutDocket, RolloutDocketService


def _sample_dir() -> Path:
    return Path(__file__).resolve().parents[1] / "sample_data"


class TestRolloutDocket(unittest.TestCase):
    def setUp(self) -> None:
        self.store = GateStore(":memory:")
        self.svc = RolloutDocketService(self.store)
        baseline = json.loads((_sample_dir() / "theater_domains_baseline.json").read_text(encoding="utf-8"))
        self.svc.domains.publish_topology(
            [DomainSpec.from_dict(d) for d in baseline["domains"]], now_ts=1759990000
        )
        self.svc.audience.register_schedules(
            [ExperimentSchedule.from_dict(s) for s in baseline["schedules"]]
        )

    def tearDown(self) -> None:
        self.store.close()

    def test_issue_approve_ramp_docket_on_healthy_positive_experiment(self) -> None:
        normal = json.loads((_sample_dir() / "watch_sessions_normal.json").read_text(encoding="utf-8"))
        self.svc.evaluator.ingest_watch_logs(normal["watch_events"])
        report = self.svc.evaluate_and_issue_docket(
            domain_id=normal["domain_id"],
            experiment_id=normal["experiment_id"],
            launch_ts=int(normal["launch_ts"]),
            eval_end_ts=int(normal["eval_end_ts"]),
            sample_viewers=[ViewerProfile("vw_1001", "free", "returning")],
            now_ts=1760040000,
        )
        self.assertEqual(report.docket.decision, "APPROVE_RAMP")
        self.assertTrue(report.verification.valid)
        self.assertEqual(report.docket.eval_verdict, "POSITIVE_SHIP")
        self.assertEqual(len(self.svc.list_dockets("feed_rank_domain")), 1)

    def test_issue_stop_loss_docket_trips_killswitch_and_blocks_post_routes(self) -> None:
        reg = json.loads((_sample_dir() / "bounce_regression_pack.json").read_text(encoding="utf-8"))
        self.svc.evaluator.ingest_watch_logs(reg["watch_events"])
        viewers = [ViewerProfile(f"cs_post_{i}", "free", "new_7d") for i in range(1, 10)]
        report = self.svc.evaluate_and_issue_docket(
            domain_id=reg["domain_id"],
            experiment_id=reg["experiment_id"],
            launch_ts=int(reg["launch_ts"]),
            eval_end_ts=int(reg["eval_end_ts"]),
            sample_viewers=viewers,
            now_ts=1760045000,
        )
        self.assertEqual(report.docket.decision, "STOP_LOSS_TRIPPED")
        self.assertEqual(report.docket.killswitch_version, 1)
        self.assertTrue(report.verification.valid)
        # Every viewer routed after stop-loss must receive control only.
        for route in report.post_gate_sample_routes:
            self.assertEqual(route["variant"], "control")

    def test_overlap_conflict_blocks_rollout_docket(self) -> None:
        degraded = json.loads((_sample_dir() / "degraded_edge_scenarios.json").read_text(encoding="utf-8"))
        self.svc.audience.register_schedules(
            [ExperimentSchedule.from_dict(s) for s in degraded["overlapping_schedules"]]
        )
        report = self.svc.evaluate_and_issue_docket(
            domain_id="paywall_teaser_domain",
            experiment_id="exp_overlap_early",
            launch_ts=1760000000,
            eval_end_ts=1760050000,
            now_ts=1760040000,
        )
        self.assertEqual(report.docket.decision, "BLOCKED_SCHEDULE_CONFLICT")
        self.assertTrue(report.docket.audit_trail["schedule_conflicted"])

    def test_receipt_verification_detects_tampered_docket(self) -> None:
        normal = json.loads((_sample_dir() / "watch_sessions_normal.json").read_text(encoding="utf-8"))
        self.svc.evaluator.ingest_watch_logs(normal["watch_events"])
        report = self.svc.evaluate_and_issue_docket(
            domain_id=normal["domain_id"],
            experiment_id=normal["experiment_id"],
            launch_ts=int(normal["launch_ts"]),
            eval_end_ts=int(normal["eval_end_ts"]),
            now_ts=1760040000,
        )
        verified = self.svc.verify_stored_docket(report.docket.docket_id)
        self.assertIsNotNone(verified)
        assert verified is not None
        self.assertTrue(verified.valid)

        # Mutate stored decision without updating receipt_hash -> verification must fail.
        tampered = dict(report.docket.to_dict())
        tampered["decision"] = "APPROVE_RAMP_TAMPERED"
        self.store.save_rollout_docket(tampered)
        rechecked = self.svc.verify_stored_docket(report.docket.docket_id)
        self.assertIsNotNone(rechecked)
        assert rechecked is not None
        self.assertFalse(rechecked.valid)
        self.assertIsInstance(RolloutDocket.from_store_row(tampered), RolloutDocket)

    def test_propagation_trail_records_killswitch_and_docket_events(self) -> None:
        reg = json.loads((_sample_dir() / "bounce_regression_pack.json").read_text(encoding="utf-8"))
        self.svc.evaluator.ingest_watch_logs(reg["watch_events"])
        report = self.svc.evaluate_and_issue_docket(
            domain_id=reg["domain_id"],
            experiment_id=reg["experiment_id"],
            launch_ts=int(reg["launch_ts"]),
            eval_end_ts=int(reg["eval_end_ts"]),
            now_ts=1760046000,
        )
        kinds = [p.event_kind for p in report.propagation_trail]
        self.assertIn("GUARDRAIL_KILLSWITCH_TRIPPED", kinds)
        self.assertIn("DOCKET_ISSUED", kinds)


if __name__ == "__main__":
    unittest.main()
