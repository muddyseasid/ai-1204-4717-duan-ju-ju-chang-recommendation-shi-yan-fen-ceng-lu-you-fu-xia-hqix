"""Tests for M8 binge_guard: binge-chain units, dual-track SRM, capped cluster mSPRT,
viewer rollout threshold, and rerun-stable probe/band/docket business results.

The narrative traps are encoded both as tiny hand-built cases and as the deterministic
``sample_data/binge_chain_pack.json`` fixture exercised through the public services.
"""

from __future__ import annotations

import json
import unittest
from pathlib import Path

from shortplay_ab_gate.binge_guard import (
    BingeGuardConfig,
    BingeGuardService,
    build_binge_chains,
)
from shortplay_ab_gate.cli import run_binge_scenario
from shortplay_ab_gate.core.gate_store import GateStore
from shortplay_ab_gate.domain_partition import DomainSpec
from shortplay_ab_gate.audience_filter import ExperimentSchedule
from shortplay_ab_gate.killswitch_engine import KillswitchService
from shortplay_ab_gate.rollout_docket import RolloutDocketService
from shortplay_ab_gate.sequential_eval.contracts import WatchRecord
from shortplay_ab_gate.server import dispatch_request

SAMPLE_DIR = Path(__file__).resolve().parents[1] / "sample_data"
LAUNCH = 1760000000
END = 1760086400


def wr(event_id, viewer, variant, ts, watch, duration=100.0, bounced=0, paid=0,
        drama="dr_x", episode=1, experiment="exp_binge_test") -> WatchRecord:
    return WatchRecord(
        event_id=event_id, viewer_id=viewer, experiment_id=experiment, variant=variant,
        event_ts=ts, watch_seconds=float(watch), duration_seconds=float(duration),
        bounced=bounced, paid_cents=paid, drama_id=drama, episode_no=episode,
    )


def load_pack() -> dict:
    return json.loads((SAMPLE_DIR / "binge_chain_pack.json").read_text(encoding="utf-8"))


class TestBingeChainBuilder(unittest.TestCase):
    def test_drama_and_episode_numbers_segment_consecutive_chains(self) -> None:
        records = [
            wr("e1", "u1", "control", 1000, 80, drama="dr_a", episode=1),
            wr("e2", "u1", "control", 1600, 80, drama="dr_a", episode=2),
            wr("e3", "u1", "control", 2200, 80, drama="dr_a", episode=3),
            wr("e4", "u1", "control", 2800, 80, drama="dr_a", episode=5),  # gap -> new chain
            wr("e5", "u1", "control", 3400, 80, drama="dr_a", episode=6),
            wr("e6", "u1", "control", 1200, 80, drama="dr_b", episode=1),  # other drama
        ]
        chains = build_binge_chains(records)
        by_key = {(c.drama_id, c.start_episode, c.end_episode): c for c in chains}
        self.assertEqual(
            sorted((c.drama_id, c.start_episode, c.end_episode) for c in chains),
            [("dr_a", 1, 3), ("dr_a", 5, 6), ("dr_b", 1, 1)],
        )
        first = by_key[("dr_a", 1, 3)]
        self.assertEqual(first.event_count, 3)
        self.assertEqual(first.episode_span, 3)
        self.assertEqual(first.distinct_episodes, 3)
        self.assertEqual(tuple(first.event_ids), ("e1", "e2", "e3"))

    def test_duplicate_episode_logs_stay_in_one_chain(self) -> None:
        records = [
            wr("e1", "u1", "control", 1000, 80, drama="dr_a", episode=1),
            wr("e2", "u1", "control", 1600, 80, drama="dr_a", episode=2),
            wr("e2b", "u1", "control", 1605, 80, drama="dr_a", episode=2),  # replay dup
            wr("e3", "u1", "control", 2200, 80, drama="dr_a", episode=3),
        ]
        chains = build_binge_chains(records)
        self.assertEqual(len(chains), 1)
        self.assertEqual(chains[0].event_count, 4)
        self.assertEqual(chains[0].distinct_episodes, 3)
        self.assertEqual(chains[0].end_episode, 3)

    def test_optional_time_gap_splits_chain(self) -> None:
        records = [
            wr("e1", "u1", "control", 0, 80, drama="dr_a", episode=1),
            wr("e2", "u1", "control", 10_000, 80, drama="dr_a", episode=2),
        ]
        no_gap = build_binge_chains(records)
        self.assertEqual(len(no_gap), 1)
        with_gap = build_binge_chains(records, chain_gap_seconds=3600)
        self.assertEqual(len(with_gap), 2)

    def test_chain_inventory_invariant_to_input_order(self) -> None:
        records = [
            wr(f"e{i}", f"u{i % 4}", ["control", "treat"][i % 2], 1000 + i * 600,
               70 + (i % 10), drama=f"dr_{i % 3}", episode=(i % 5) + 1)
            for i in range(40)
        ]
        forward = build_binge_chains(records)
        reversed_records = list(reversed(records))
        # Deterministic bijection (13 is coprime to 40) -> a genuine permutation.
        mixed = [records[(i * 13 + 7) % len(records)] for i in range(len(records))]
        reverse = build_binge_chains(reversed_records)
        mixed_chains = build_binge_chains(mixed)
        self.assertEqual([c.to_dict() for c in forward], [c.to_dict() for c in reverse])
        self.assertEqual([c.to_dict() for c in forward], [c.to_dict() for c in mixed_chains])


class TestDepthAwareSRM(unittest.TestCase):
    def setUp(self) -> None:
        self.svc = BingeGuardService()
        self.pack = load_pack()

    def test_depth_shift_row_imbalance_is_classified_not_alert(self) -> None:
        scenario = self.pack["scenarios"]["depth_activity_shift"]
        report = self.svc.analyze_payload(scenario)
        probe = report.probe
        self.assertEqual(probe.status_code, "ACTIVITY_DEPTH_SHIFT")
        self.assertFalse(probe.srm_alert)  # authoritative viewer unit is healthy
        self.assertTrue(probe.activity_shift.shift_detected)
        self.assertGreaterEqual(probe.activity_shift.depth_ratio, 1.25)
        # Viewer counts are exactly balanced (100 vs 100).
        self.assertEqual(probe.traffic_srm.total_exposures, 200)
        self.assertAlmostEqual(probe.traffic_srm.chi_square, 0.0, places=6)
        self.assertEqual(probe.traffic_srm.p_value, 1.0)
        # The naive row track would have screamed SRM_ALERT.
        self.assertEqual(probe.record_srm.status_code, "SRM_ALERT")
        self.assertTrue(probe.record_srm.srm_alert)
        self.assertGreater(probe.record_srm.chi_square, 100.0)
        # The long-tail viewer is identified as a capped heavy cluster.
        heavy = next(v for v in report.arms["treatment_binge_boost"].viewers
                     if v.viewer_id == "ds_heavy_tail")
        self.assertEqual(heavy.episode_count, 270)
        self.assertTrue(heavy.is_heavy)
        self.assertEqual(heavy.weight, BingeGuardConfig().max_episodes_per_viewer)

    def test_real_viewer_imbalance_still_raises_srm_alert(self) -> None:
        scenario = self.pack["scenarios"]["real_traffic_imbalance"]
        report = self.svc.analyze_payload(scenario)
        self.assertEqual(report.probe.status_code, "SRM_ALERT")
        self.assertTrue(report.probe.srm_alert)
        self.assertLess(report.probe.p_value, 0.001)

        # The killswitch policy must still trip on the authoritative traffic result.
        store = GateStore(":memory:")
        try:
            from shortplay_ab_gate.domain_partition import DomainPartitionService
            DomainPartitionService(store).publish_topology(
                [DomainSpec.from_dict(self.pack["domain"])], now_ts=1759990000
            )
            ks = KillswitchService(store)
            decision = ks.evaluate_and_enforce(
                domain_id=self.pack["domain"]["domain_id"],
                srm_result=report.probe.traffic_srm,
                seq_verdict=report.verdict,
                now_ts=1760040000,
            )
            self.assertTrue(decision.should_trip)
            self.assertEqual(decision.reason_code, "SRM_IMBALANCE_BREACH")
            self.assertTrue(store.get_killswitch(self.pack["domain"]["domain_id"])["tripped"])
        finally:
            store.close()

    def test_empty_and_tiny_batches_return_safe_codes(self) -> None:
        empty = self.svc.analyze_records(
            "exp_empty_binge", [], launch_ts=LAUNCH, eval_end_ts=END,
            treatment_variant="treat", expected_weights={"control": 0.5, "treat": 0.5},
        )
        self.assertEqual(empty.probe.status_code, "EMPTY_EXPOSURE_SLICE")
        self.assertFalse(empty.probe.srm_alert)
        self.assertEqual(empty.verdict.verdict, "INSUFFICIENT_DATA")
        self.assertTrue(empty.fingerprint)

        tiny = [
            wr("t1", "u1", "control", LAUNCH + 10, 80, drama="d", episode=1),
            wr("t2", "u2", "treat", LAUNCH + 20, 80, drama="d", episode=1),
        ]
        report = self.svc.analyze_records(
            "exp_tiny_binge", tiny, launch_ts=LAUNCH, eval_end_ts=END,
            treatment_variant="treat", expected_weights={"control": 0.5, "treat": 0.5},
        )
        self.assertEqual(report.probe.status_code, "INSUFFICIENT_EXPOSURES")
        self.assertEqual(report.verdict.verdict, "INSUFFICIENT_DATA")


class TestClusterSequentialRobustness(unittest.TestCase):
    def setUp(self) -> None:
        self.svc = BingeGuardService()
        self.pack = load_pack()

    def test_heavy_long_tail_does_not_falsify_cluster_conclusion(self) -> None:
        scenario = self.pack["scenarios"]["heavy_tail_false_lift"]
        report = self.svc.analyze_payload(scenario)
        # The naive row-level estimator is fooled by the 300-episode tail...
        self.assertIsNotNone(report.naive_verdict)
        self.assertEqual(report.naive_verdict.verdict, "POSITIVE_SHIP")
        self.assertLess(report.naive_verdict.always_valid_p, 0.01)
        # ...while the capped viewer-cluster band stays inconclusive and covers zero.
        self.assertEqual(report.verdict.verdict, "INCONCLUSIVE_CONTINUE")
        self.assertGreaterEqual(report.verdict.always_valid_p, 0.05)
        self.assertLessEqual(report.verdict.ci_low, 0.0)
        self.assertGreaterEqual(report.verdict.ci_high, 0.0)

        treat = report.arms["treatment_heavy_tail"]
        self.assertEqual(treat.viewer_count, 31)  # 30 ordinary + 1 heavy cluster
        self.assertEqual(treat.episode_count, 360)
        self.assertLessEqual(treat.top_viewer_weight_share, 0.25)  # cap bounds leverage
        self.assertGreater(treat.effective_sample_size, 20.0)  # Kish ESS near cluster n
        heavy_chain = next(c for c in report.chains if c.viewer_id == "ht_heavy_tail")
        self.assertEqual(heavy_chain.event_count, 300)
        self.assertEqual(heavy_chain.drama_id, "dr_heavy_finale")

    def test_episode_rows_cannot_satisfy_viewer_rollout_threshold(self) -> None:
        scenario = self.pack["scenarios"]["viewer_threshold_gaming"]
        report = self.svc.analyze_payload(scenario)
        self.assertEqual(report.probe.status_code, "INSUFFICIENT_EXPOSURES")
        self.assertEqual(report.verdict.verdict, "INSUFFICIENT_DATA")
        self.assertEqual(report.verdict.treatment_stats.sample_count, 3)
        self.assertEqual(report.verdict.control_stats.sample_count, 12)
        # 600 treatment rows exist but must not count as 600 samples.
        self.assertEqual(report.arms["treatment_threshold_game"].episode_count, 600)
        self.assertEqual(report.arms["treatment_threshold_game"].viewer_count, 3)

    def test_genuine_cross_viewer_effect_still_ships(self) -> None:
        scenario = self.pack["scenarios"]["true_viewer_effect"]
        report = self.svc.analyze_payload(scenario)
        self.assertEqual(report.probe.status_code, "HEALTHY")
        self.assertEqual(report.verdict.verdict, "POSITIVE_SHIP")
        self.assertGreater(report.verdict.cuped_effect, 0.08)
        self.assertLess(report.verdict.always_valid_p, 0.01)
        self.assertGreater(report.verdict.ci_low, 0.0)

    def test_capped_weights_reduce_heavy_leverage_in_small_handbuilt_case(self) -> None:
        config = BingeGuardConfig(max_episodes_per_viewer=5, heavy_viewer_episodes=10)
        svc = BingeGuardService(config=config)
        records = []
        # 10 control viewers, one episode each.
        for i in range(10):
            records.append(wr(f"c{i}", f"cv{i}", "control", LAUNCH + 100 + i, 80,
                               drama="d", episode=1))
            records.append(wr(f"cpre{i}", f"cv{i}", "control", LAUNCH - 1000 + i, 80,
                             drama="d", episode=1))
        # Treatment: 10 ordinary viewers + one 50-episode heavy viewer.
        for i in range(10):
            records.append(wr(f"t{i}", f"tv{i}", "treat", LAUNCH + 200 + i, 80,
                               drama="d", episode=1))
            records.append(wr(f"tpre{i}", f"tv{i}", "treat", LAUNCH - 1000 + i, 80,
                             drama="d", episode=1))
        for ep in range(1, 51):
            records.append(wr(f"h{ep}", "heavy", "treat", LAUNCH + 500 + ep * 60, 99,
                               drama="d_long", episode=ep))
        records.append(wr("hpre", "heavy", "treat", LAUNCH - 2000, 80,
                          drama="d_long", episode=1))
        report = svc.analyze_records(
            "exp_cap", records, launch_ts=LAUNCH, eval_end_ts=END,
            treatment_variant="treat", expected_weights={"control": 0.5, "treat": 0.5},
            include_naive_contrast=False,
        )
        treat = report.arms["treat"]
        heavy = next(v for v in treat.viewers if v.viewer_id == "heavy")
        self.assertEqual(heavy.episode_count, 50)
        self.assertEqual(heavy.weight, 5)  # capped at config
        self.assertEqual(treat.total_weight, 10 + 5)
        self.assertAlmostEqual(treat.top_viewer_weight_share, 5 / 15, places=6)


class TestRerunDeterminism(unittest.TestCase):
    def test_same_batch_reversed_and_rotated_order_identical_report(self) -> None:
        scenario = load_pack()["scenarios"]["heavy_tail_false_lift"]
        svc = BingeGuardService()
        first = svc.analyze_payload(scenario)

        reversed_payload = dict(scenario)
        reversed_payload["watch_events"] = list(reversed(scenario["watch_events"]))
        second = svc.analyze_payload(reversed_payload)

        events = scenario["watch_events"]
        rotated = events[len(events) // 2:] + events[:len(events) // 2]
        rotated_payload = dict(scenario)
        rotated_payload["watch_events"] = rotated
        third = svc.analyze_payload(rotated_payload)

        self.assertEqual(first.fingerprint, second.fingerprint)
        self.assertEqual(first.fingerprint, third.fingerprint)
        self.assertEqual(first.to_dict(), second.to_dict())
        self.assertEqual(first.to_dict(), third.to_dict())
        # The confidence band and probe numbers are bit-stable across reruns.
        self.assertEqual(first.probe.to_dict(), second.probe.to_dict())
        self.assertEqual(first.verdict.to_dict(), second.verdict.to_dict())


class TestBingeDocketEntry(unittest.TestCase):
    def _build_pack_store(self) -> tuple[GateStore, RolloutDocketService, dict]:
        pack = load_pack()
        store = GateStore(":memory:")
        svc = RolloutDocketService(store)
        svc.domains.publish_topology(
            [DomainSpec.from_dict(pack["domain"])], now_ts=1759990000
        )
        svc.audience.register_schedules([ExperimentSchedule.from_dict(pack["schedule"])])
        return store, svc, pack

    def test_depth_shift_docket_holds_without_false_killswitch_and_reruns_same_receipt(self) -> None:
        store, svc, pack = self._build_pack_store()
        try:
            scenario = pack["scenarios"]["depth_activity_shift"]
            svc.evaluator.ingest_watch_logs(scenario["watch_events"])
            report = svc.evaluate_and_issue_docket(
                domain_id=pack["domain"]["domain_id"],
                experiment_id=scenario["experiment_id"],
                launch_ts=int(scenario["launch_ts"]),
                eval_end_ts=int(scenario["eval_end_ts"]),
                now_ts=1760040000,
            )
            self.assertEqual(report.docket.decision, "HOLD_MONITOR")
            self.assertEqual(report.docket.srm_status, "ACTIVITY_DEPTH_SHIFT")
            self.assertEqual(report.docket.eval_verdict, "INCONCLUSIVE_CONTINUE")
            self.assertTrue(report.verification.valid)
            self.assertFalse(svc.killswitch.get_state(pack["domain"]["domain_id"]).tripped)
            self.assertEqual(report.docket.killswitch_version, 0)
            summary = report.docket.audit_trail["binge_guard"]
            self.assertIsNotNone(summary["fingerprint"])
            self.assertEqual(summary["probe_status"], "ACTIVITY_DEPTH_SHIFT")
            receipt = report.docket.receipt_hash

            # Re-issuing the same batch in the same store yields the same sealed result.
            again = svc.evaluate_and_issue_docket(
                domain_id=pack["domain"]["domain_id"],
                experiment_id=scenario["experiment_id"],
                launch_ts=int(scenario["launch_ts"]),
                eval_end_ts=int(scenario["eval_end_ts"]),
                now_ts=1760040000,
            )
            self.assertEqual(again.docket.receipt_hash, receipt)
            self.assertEqual(again.docket.decision, "HOLD_MONITOR")
        finally:
            store.close()

        # Independent store + reversed ingestion order -> identical business receipt.
        store2, svc2, pack2 = self._build_pack_store()
        try:
            scenario = pack2["scenarios"]["depth_activity_shift"]
            svc2.evaluator.ingest_watch_logs(list(reversed(scenario["watch_events"])))
            rerun = svc2.evaluate_and_issue_docket(
                domain_id=pack2["domain"]["domain_id"],
                experiment_id=scenario["experiment_id"],
                launch_ts=int(scenario["launch_ts"]),
                eval_end_ts=int(scenario["eval_end_ts"]),
                now_ts=1760040000,
            )
            self.assertEqual(rerun.docket.decision, "HOLD_MONITOR")
            self.assertEqual(rerun.docket.receipt_hash, receipt)
            self.assertEqual(
                rerun.binge_report["fingerprint"],
                report.binge_report["fingerprint"],
            )
            self.assertTrue(rerun.verification.valid)
        finally:
            store2.close()

    def test_legacy_row_path_still_false_trips_on_depth_shift_but_default_does_not(self) -> None:
        pack = load_pack()
        scenario = pack["scenarios"]["depth_activity_shift"]

        legacy_store = GateStore(":memory:")
        try:
            legacy_svc = RolloutDocketService(legacy_store)
            legacy_svc.domains.publish_topology(
                [DomainSpec.from_dict(pack["domain"])], now_ts=1759990000
            )
            legacy_svc.audience.register_schedules(
                [ExperimentSchedule.from_dict(pack["schedule"])]
            )
            legacy_svc.evaluator.ingest_watch_logs(scenario["watch_events"])
            legacy_report = legacy_svc.evaluate_and_issue_docket(
                domain_id=pack["domain"]["domain_id"],
                experiment_id=scenario["experiment_id"],
                launch_ts=int(scenario["launch_ts"]),
                eval_end_ts=int(scenario["eval_end_ts"]),
                now_ts=1760040000,
                binge_aware=False,
            )
            # The old entry treats rows as samples: row SRM alert -> false stop-loss.
            self.assertEqual(legacy_report.docket.decision, "STOP_LOSS_TRIPPED")
            self.assertEqual(legacy_report.docket.srm_status, "SRM_ALERT")
            self.assertEqual(legacy_report.docket.killswitch_version, 1)
            self.assertTrue(
                any("SRM_IMBALANCE_BREACH" in d for d in legacy_report.docket.audit_trail["breach_details"])
                or legacy_report.docket.audit_trail["killswitch_reason"] == "SRM_IMBALANCE_BREACH"
            )
        finally:
            legacy_store.close()

    def test_depth_shift_with_genuine_lift_still_approves(self) -> None:
        """ACTIVITY_DEPTH_SHIFT must not block a real cluster-confirmed positive lift."""
        records: list[WatchRecord] = []
        for i in range(80):
            base = 78 + (i % 6)
            records.append(wr(f"ccpre{i}", f"cc{i}", "control", LAUNCH - 86400 + i * 10,
                              base, drama="dr_pre"))
            records.append(wr(f"cc{i}", f"cc{i}", "control", LAUNCH + 100 + i * 10,
                              base, drama="dr_dc", episode=1))
        for i in range(80):
            base = 78 + (i % 6)
            records.append(wr(f"ttpre{i}", f"tt{i}", "treatment_combo",
                              LAUNCH - 86400 + i * 10, base, drama="dr_pre"))
            for ep in (1, 2, 3):  # strategy lifts episodes per viewer (depth ratio ~3)
                records.append(wr(f"tt{i}_{ep}", f"tt{i}", "treatment_combo",
                                  LAUNCH + 1000 + i * 20 + ep * 500, min(100, base + 9),
                                  drama=f"dr_dt{i % 3}", episode=ep))
        report = BingeGuardService().analyze_records(
            "exp_combo", records, launch_ts=LAUNCH, eval_end_ts=END,
            treatment_variant="treatment_combo",
            expected_weights={"control": 0.5, "treatment_combo": 0.5},
            include_naive_contrast=False,
        )
        self.assertEqual(report.probe.status_code, "ACTIVITY_DEPTH_SHIFT")
        self.assertTrue(report.probe.activity_shift.shift_detected)
        self.assertEqual(report.verdict.verdict, "POSITIVE_SHIP")
        from shortplay_ab_gate.rollout_docket.docket_ledger import decide_rollout_action
        decision, _rationale = decide_rollout_action(
            schedule_conflicted=False,
            killswitch_tripped=False,
            srm_status=report.probe.status_code,
            eval_verdict=report.verdict.verdict,
        )
        self.assertEqual(decision, "APPROVE_RAMP")

    def test_standard_healthy_docket_carries_binge_evidence_and_still_approves(self) -> None:
        baseline = json.loads((SAMPLE_DIR / "theater_domains_baseline.json").read_text("utf-8"))
        normal = json.loads((SAMPLE_DIR / "watch_sessions_normal.json").read_text("utf-8"))
        store = GateStore(":memory:")
        try:
            svc = RolloutDocketService(store)
            svc.domains.publish_topology(
                [DomainSpec.from_dict(d) for d in baseline["domains"]], now_ts=1759990000
            )
            svc.audience.register_schedules(
                [ExperimentSchedule.from_dict(s) for s in baseline["schedules"]]
            )
            svc.evaluator.ingest_watch_logs(normal["watch_events"])
            report = svc.evaluate_and_issue_docket(
                domain_id=normal["domain_id"],
                experiment_id=normal["experiment_id"],
                launch_ts=int(normal["launch_ts"]),
                eval_end_ts=int(normal["eval_end_ts"]),
                now_ts=1760040000,
            )
            self.assertEqual(report.docket.decision, "APPROVE_RAMP")
            self.assertEqual(report.docket.eval_verdict, "POSITIVE_SHIP")
            self.assertIsNotNone(report.binge_report)
            self.assertEqual(report.docket.audit_trail["sampling_unit"], "viewer_cluster_capped")
            self.assertTrue(report.docket.audit_trail["binge_guard"]["fingerprint"])
        finally:
            store.close()


class TestBingeHttpAndCli(unittest.TestCase):
    def test_http_binge_analyze_endpoint(self) -> None:
        pack = load_pack()
        scenario = pack["scenarios"]["viewer_threshold_gaming"]
        store = GateStore(":memory:")
        try:
            code, body = dispatch_request(
                "POST", "/api/binge/analyze",
                {
                    "experiment_id": scenario["experiment_id"],
                    "launch_ts": scenario["launch_ts"],
                    "eval_end_ts": scenario["eval_end_ts"],
                    "treatment_variant": scenario["treatment_variant"],
                    "expected_weights": scenario["expected_weights"],
                    "watch_events": scenario["watch_events"][:60],
                },
                store,
            )
            self.assertEqual(code, 200)
            self.assertIn("probe", body)
            self.assertIn("fingerprint", body)
            self.assertEqual(body["probe"]["status_code"], "INSUFFICIENT_EXPOSURES")
            self.assertEqual(body["sequential"]["verdict"], "INSUFFICIENT_DATA")
        finally:
            store.close()

    def test_legacy_probe_and_eval_endpoints_support_binge_aware_flag(self) -> None:
        pack = load_pack()
        shift = pack["scenarios"]["depth_activity_shift"]
        heavy = pack["scenarios"]["heavy_tail_false_lift"]
        store = GateStore(":memory:")
        try:
            code, probe_body = dispatch_request(
                "POST", "/api/probe/srm",
                {
                    "experiment_id": shift["experiment_id"],
                    "launch_ts": shift["launch_ts"],
                    "eval_end_ts": shift["eval_end_ts"],
                    "treatment_variant": shift["treatment_variant"],
                    "expected_weights": shift["expected_weights"],
                    "watch_events": shift["watch_events"],
                    "binge_aware": True,
                },
                store,
            )
            self.assertEqual(code, 200)
            self.assertEqual(probe_body["status_code"], "ACTIVITY_DEPTH_SHIFT")
            self.assertFalse(probe_body["srm_alert"])
            self.assertIn("traffic_srm", probe_body)
            self.assertIn("record_srm", probe_body)

            code, eval_body = dispatch_request(
                "POST", "/api/eval/sequential",
                {
                    "experiment_id": heavy["experiment_id"],
                    "launch_ts": heavy["launch_ts"],
                    "eval_end_ts": heavy["eval_end_ts"],
                    "treatment_variant": heavy["treatment_variant"],
                    "watch_events": heavy["watch_events"],
                    "binge_aware": True,
                },
                store,
            )
            self.assertEqual(code, 200)
            self.assertEqual(eval_body["verdict"], "INCONCLUSIVE_CONTINUE")
            # sample_count is the distinct viewer-cluster count (31), not 360 rows.
            self.assertEqual(eval_body["treatment_stats"]["sample_count"], 31)
        finally:
            store.close()

    def test_cli_binge_pack_all_scenarios_and_reruns_pass(self) -> None:
        result = run_binge_scenario(":memory:")
        self.assertEqual(result["mode"], "binge")
        self.assertEqual(result["scenario_count"], 5)
        self.assertTrue(result["all_rerun_consistent"])
        self.assertTrue(result["all_expectations_met"],
                        msg=json.dumps(result["scenarios"], ensure_ascii=False, indent=2))
        self.assertTrue(result["flagship_docket_rerun_consistent"])
        self.assertEqual(result["flagship_docket"]["decision"], "HOLD_MONITOR")
        self.assertEqual(result["flagship_docket"]["srm_status"], "ACTIVITY_DEPTH_SHIFT")
        self.assertFalse(result["flagship_docket"]["killswitch_tripped"])
        self.assertTrue(result["flagship_docket"]["receipt_valid"])


if __name__ == "__main__":
    unittest.main()
