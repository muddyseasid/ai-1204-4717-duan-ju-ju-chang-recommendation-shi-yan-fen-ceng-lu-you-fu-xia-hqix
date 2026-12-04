"""Unit tests for M6 killswitch_engine (auto guardrail trip, TRAP-26 optimistic locking, propagation)."""

from __future__ import annotations

import unittest

from shortplay_ab_gate.core.gate_store import GateStore, OptimisticLockConflict
from shortplay_ab_gate.domain_partition import DomainPartitionService, DomainSpec
from shortplay_ab_gate.imbalance_probe import BucketObservation, ImbalanceProbeService
from shortplay_ab_gate.killswitch_engine import KillswitchService
from shortplay_ab_gate.sequential_eval import SequentialEvalService, WatchRecord


class TestKillswitchEngine(unittest.TestCase):
    def setUp(self) -> None:
        self.store = GateStore(":memory:")
        DomainPartitionService(self.store).publish_topology(
            [
                DomainSpec("root", None, "root", 10000, "rs"),
                DomainSpec("hook_dom", "root", "hook", 4000, "hs"),
            ],
            now_ts=1759990000,
        )
        self.ks = KillswitchService(self.store)
        self.probe = ImbalanceProbeService(self.store)
        self.eval_svc = SequentialEvalService(self.store)

    def tearDown(self) -> None:
        self.store.close()

    def test_auto_trips_on_srm_imbalance_alert(self) -> None:
        srm = self.probe.probe_observations(
            "exp_srm_trip",
            [
                BucketObservation("control", exposures=700, bounces=40, completions=550),
                BucketObservation("treat_x", exposures=300, bounces=20, completions=220),
            ],
            {"control": 0.5, "treat_x": 0.5},
        )
        decision = self.ks.evaluate_and_enforce("hook_dom", srm_result=srm, now_ts=1760005000)
        self.assertTrue(decision.should_trip)
        self.assertEqual(decision.reason_code, "SRM_IMBALANCE_BREACH")
        self.assertTrue(decision.state.tripped)
        self.assertEqual(decision.state.lock_version, 1)
        self.assertIn("treat_x", decision.blocked_variants)

    def test_auto_trips_on_bounce_spike_and_sequential_degradation(self) -> None:
        records = []
        for idx in range(14):
            records.append(WatchRecord(f"pc_{idx}", f"c_{idx}", "exp_b", "control", 900 + idx, 78, 100, 0))
            records.append(WatchRecord(f"ic_{idx}", f"c_{idx}", "exp_b", "control", 1100 + idx, 77, 100, 0))
            records.append(WatchRecord(f"pt_{idx}", f"t_{idx}", "exp_b", "treat_fast", 900 + idx, 78, 100, 0))
            records.append(WatchRecord(f"it_{idx}", f"t_{idx}", "exp_b", "treat_fast", 1100 + idx, 40, 100, 1))

        verdict = self.eval_svc.evaluate_records(
            "exp_b", records, launch_ts=1000, eval_end_ts=2000, treatment_variant="treat_fast"
        )
        decision = self.ks.evaluate_and_enforce("hook_dom", seq_verdict=verdict, now_ts=1760006000)
        self.assertTrue(decision.should_trip)
        self.assertTrue(decision.state.tripped)
        self.assertIn("treat_fast", decision.state.blocked_variants)
        self.assertGreaterEqual(len(decision.breach_details), 2)

    def test_healthy_metrics_do_not_trip_killswitch(self) -> None:
        srm = self.probe.probe_observations(
            "exp_ok",
            [
                BucketObservation("control", exposures=200, bounces=15, completions=165, paid_users=20, paid_cents=6000),
                BucketObservation("treat_ok", exposures=202, bounces=14, completions=172, paid_users=22, paid_cents=6600),
            ],
            {"control": 0.5, "treat_ok": 0.5},
        )
        decision = self.ks.evaluate_and_enforce("hook_dom", srm_result=srm)
        self.assertFalse(decision.should_trip)
        self.assertFalse(decision.state.tripped)
        self.assertEqual(decision.state.lock_version, 0)

    def test_trap26_optimistic_lock_rejects_stale_killswitch_trip_and_reset(self) -> None:
        """TRAP-26: stale expected_version cannot overwrite newer killswitch state."""
        trip = self.ks.trip_manual(
            "hook_dom",
            blocked_variants=["treat_fast"],
            reason_code="MANUAL_INCIDENT",
            expected_version=0,
            now_ts=1760007000,
        )
        self.assertEqual(trip.state.lock_version, 1)

        with self.assertRaises(OptimisticLockConflict) as ctx:
            self.ks.trip_manual(
                "hook_dom",
                blocked_variants=["*"],
                reason_code="STALE_OVERWRITE",
                expected_version=0,
            )
        self.assertEqual(ctx.exception.actual, 1)

        with self.assertRaises(OptimisticLockConflict):
            self.ks.reset_killswitch("hook_dom", expected_version=0)

        reset_state = self.ks.reset_killswitch("hook_dom", expected_version=1, now_ts=1760008000)
        self.assertFalse(reset_state.tripped)
        self.assertEqual(reset_state.lock_version, 2)

    def test_trip_invalidates_domain_routing_cache_and_writes_propagation_log(self) -> None:
        self.store.put_routing_cache(
            session_id="sess_ks_1",
            domain_id="hook_dom",
            domain_digest="d1",
            salt_digest="s1",
            killswitch_version=0,
            assigned_experiment_id="exp_b",
            assigned_variant="treat_fast",
            bucket_slot=7777,
            payload={"variant": "treat_fast"},
            now_ts=1760001000,
        )
        decision = self.ks.trip_manual(
            "hook_dom",
            blocked_variants=["treat_fast"],
            reason_code="EMERGENCY_BOUNCE",
            expected_version=0,
            now_ts=1760002000,
        )
        self.assertEqual(decision.invalidated_cache_rows, 1)
        self.assertIsNone(self.store.get_routing_cache("sess_ks_1", "hook_dom"))
        logs = self.store.list_propagations("hook_dom")
        self.assertTrue(any(row["event_kind"] == "KILLSWITCH_TRIPPED" for row in logs))


if __name__ == "__main__":
    unittest.main()
