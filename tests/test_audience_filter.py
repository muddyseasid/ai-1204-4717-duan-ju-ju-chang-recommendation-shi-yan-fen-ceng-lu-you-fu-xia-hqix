"""Unit tests for M2 audience_filter (TRAP-23 half-open windows, TRAP-25 overlap conflicts)."""

from __future__ import annotations

import unittest

from shortplay_ab_gate.audience_filter import (
    AudienceFilterService,
    ExperimentSchedule,
    ScheduleValidationError,
    ViewerProfile,
)
from shortplay_ab_gate.core.gate_store import GateStore
from shortplay_ab_gate.domain_partition import DomainPartitionService, DomainSpec


class TestAudienceFilter(unittest.TestCase):
    def setUp(self) -> None:
        self.store = GateStore(":memory:")
        DomainPartitionService(self.store).publish_topology(
            [
                DomainSpec("root", None, "root", 10000, "r_salt"),
                DomainSpec("feed_dom", "root", "feed", 5000, "f_salt"),
            ],
            now_ts=1759990000,
        )
        self.svc = AudienceFilterService(self.store)

    def tearDown(self) -> None:
        self.store.close()

    def test_trap23_half_open_window_boundaries_and_adjacent_schedules(self) -> None:
        """TRAP-23: [start_ts, end_ts) includes start_ts, excludes end_ts, and adjacent windows do not overlap."""
        s1 = ExperimentSchedule(
            experiment_id="exp_day1",
            domain_id="feed_dom",
            treatment_weights={"control": 0.5, "treat_a": 0.5},
            target_tiers=("free", "vip_silver"),
            target_cohorts=("returning",),
            start_ts=1000,
            end_ts=2000,
            salt="s1",
        )
        s2 = ExperimentSchedule(
            experiment_id="exp_day2",
            domain_id="feed_dom",
            treatment_weights={"control": 0.5, "treat_b": 0.5},
            target_tiers=("free", "vip_silver"),
            target_cohorts=("returning",),
            start_ts=2000,
            end_ts=3000,
            salt="s2",
        )
        audit = self.svc.register_schedules([s1, s2])["feed_dom"]
        self.assertEqual(audit.overlaps, [])
        self.assertEqual(audit.active_non_conflicting, 2)

        viewer = ViewerProfile("u1", tier="free", cohort="returning")
        # Before start: neither eligible.
        self.assertEqual(self.svc.match_viewer(viewer, "feed_dom", 999).eligible_experiments, [])
        # Exact start_ts of s1: only s1 eligible.
        d_start = self.svc.match_viewer(viewer, "feed_dom", 1000)
        self.assertEqual([e.experiment_id for e in d_start.eligible_experiments], ["exp_day1"])
        # Exact boundary 2000 == s1.end_ts == s2.start_ts: only s2 eligible (no gap, no double-match).
        d_boundary = self.svc.match_viewer(viewer, "feed_dom", 2000)
        self.assertEqual([e.experiment_id for e in d_boundary.eligible_experiments], ["exp_day2"])
        # Exact end_ts of s2: excluded.
        self.assertEqual(self.svc.match_viewer(viewer, "feed_dom", 3000).eligible_experiments, [])

    def test_trap25_overlapping_same_domain_schedules_flagged_and_blocked(self) -> None:
        """TRAP-25: overlapping schedules in the same mutually exclusive domain are flagged as conflict."""
        s1 = ExperimentSchedule(
            experiment_id="exp_ov_1",
            domain_id="feed_dom",
            treatment_weights={"control": 0.5, "treat_1": 0.5},
            target_tiers=("free",),
            target_cohorts=("returning",),
            start_ts=1000,
            end_ts=2500,
            salt="ov1",
        )
        s2 = ExperimentSchedule(
            experiment_id="exp_ov_2",
            domain_id="feed_dom",
            treatment_weights={"control": 0.5, "treat_2": 0.5},
            target_tiers=("free",),
            target_cohorts=("returning",),
            start_ts=2000,
            end_ts=3500,
            salt="ov2",
        )
        audit = self.svc.register_schedules([s1, s2])["feed_dom"]
        self.assertEqual(len(audit.overlaps), 1)
        self.assertEqual(audit.overlaps[0].overlap_seconds, 500)
        self.assertEqual(audit.conflicted_experiment_ids, ["exp_ov_1", "exp_ov_2"])

        viewer = ViewerProfile("u2", tier="free", cohort="returning")
        decision = self.svc.match_viewer(viewer, "feed_dom", 2200)
        self.assertEqual(decision.eligible_experiments, [])
        self.assertIn("SCHEDULE_OVERLAP_CONFLICT", decision.rejected_reasons["exp_ov_1"])

    def test_tier_and_cohort_targeting_filtering(self) -> None:
        sched = ExperimentSchedule(
            experiment_id="exp_vip_new",
            domain_id="feed_dom",
            treatment_weights={"control": 0.5, "treat_vip": 0.5},
            target_tiers=("vip_gold",),
            target_cohorts=("new_7d",),
            start_ts=1000,
            end_ts=5000,
            salt="vip_s",
        )
        self.svc.register_schedules([sched])

        match = self.svc.match_viewer(ViewerProfile("v1", "vip_gold", "new_7d"), "feed_dom", 1500)
        self.assertEqual(len(match.eligible_experiments), 1)

        wrong_tier = self.svc.match_viewer(ViewerProfile("v2", "free", "new_7d"), "feed_dom", 1500)
        self.assertEqual(wrong_tier.eligible_experiments, [])
        self.assertIn("TIER_MISMATCH", wrong_tier.rejected_reasons["exp_vip_new"])

        wrong_cohort = self.svc.match_viewer(
            ViewerProfile("v3", "vip_gold", "returning"), "feed_dom", 1500
        )
        self.assertEqual(wrong_cohort.eligible_experiments, [])
        self.assertIn("COHORT_MISMATCH", wrong_cohort.rejected_reasons["exp_vip_new"])

    def test_rejects_invalid_interval_and_weight_sum(self) -> None:
        bad_window = ExperimentSchedule(
            experiment_id="exp_bad_win",
            domain_id="feed_dom",
            treatment_weights={"control": 0.5, "treat": 0.5},
            target_tiers=("free",),
            target_cohorts=("returning",),
            start_ts=2000,
            end_ts=2000,
            salt="bw",
        )
        with self.assertRaises(ScheduleValidationError):
            self.svc.register_schedules([bad_window])

        bad_weights = ExperimentSchedule(
            experiment_id="exp_bad_w",
            domain_id="feed_dom",
            treatment_weights={"control": 0.4, "treat": 0.4},
            target_tiers=("free",),
            target_cohorts=("returning",),
            start_ts=1000,
            end_ts=2000,
            salt="bw2",
        )
        with self.assertRaises(ScheduleValidationError):
            self.svc.register_schedules([bad_weights])

    def test_match_viewer_reflects_live_killswitch_state(self) -> None:
        sched = ExperimentSchedule(
            experiment_id="exp_ks_check",
            domain_id="feed_dom",
            treatment_weights={"control": 0.5, "treat_k": 0.5},
            target_tiers=("free",),
            target_cohorts=("returning",),
            start_ts=1000,
            end_ts=5000,
            salt="ks_s",
        )
        self.svc.register_schedules([sched])
        self.store.save_killswitch_with_lock(
            domain_id="feed_dom",
            tripped=True,
            blocked_variants=["treat_k"],
            reason_code="BOUNCE_SPIKE",
            trigger_metric="bounce_lift",
            observed_value=0.12,
            threshold_value=0.05,
            expected_version=0,
        )
        decision = self.svc.match_viewer(ViewerProfile("v9", "free", "returning"), "feed_dom", 1200)
        self.assertTrue(decision.killswitch_tripped)
        self.assertEqual(decision.blocked_variants, ("treat_k",))


if __name__ == "__main__":
    unittest.main()
