"""Unit tests for M3 salt_router (TRAP-53 batch invariance, TRAP-54 stale cache invalidation)."""

from __future__ import annotations

import unittest

from shortplay_ab_gate.audience_filter import (
    AudienceFilterService,
    ExperimentSchedule,
    ViewerProfile,
)
from shortplay_ab_gate.core.gate_store import GateStore
from shortplay_ab_gate.domain_partition import DomainPartitionService, DomainSpec
from shortplay_ab_gate.salt_router import RoutingRequest, SaltRouterService


class TestSaltRouter(unittest.TestCase):
    def setUp(self) -> None:
        self.store = GateStore(":memory:")
        self.domains = DomainPartitionService(self.store)
        self.domains.publish_topology(
            [
                DomainSpec("root", None, "root", 10000, "root_salt_0"),
                DomainSpec("feed_dom", "root", "feed", 5000, "feed_salt_v1"),
            ],
            now_ts=1759990000,
        )
        self.audience = AudienceFilterService(self.store)
        self.audience.register_schedules(
            [
                ExperimentSchedule(
                    experiment_id="exp_feed_1",
                    domain_id="feed_dom",
                    treatment_weights={"control": 0.5, "treat_rank": 0.5},
                    target_tiers=("free", "vip_silver"),
                    target_cohorts=("new_7d", "returning"),
                    start_ts=1000,
                    end_ts=5000,
                    salt="exp_salt_v1",
                )
            ]
        )
        self.router = SaltRouterService(self.store, audience_service=self.audience)

    def tearDown(self) -> None:
        self.store.close()

    def test_trap53_batch_invariance_single_vs_batch_and_reversed_order(self) -> None:
        """TRAP-53: single routing and batch routing (in any order) produce identical assignments."""
        reqs = [
            RoutingRequest(
                session_id=f"sess_{i}",
                domain_id="feed_dom",
                viewer=ViewerProfile(f"viewer_{i}", tier="free", cohort="returning"),
                event_ts=2000,
            )
            for i in range(25)
        ]
        singles = [self.router.route_session(r, use_cache=False) for r in reqs]
        batch_fwd = self.router.route_batch(reqs, use_cache=False).outcomes
        batch_rev = list(reversed(self.router.route_batch(list(reversed(reqs)), use_cache=False).outcomes))

        for s, bf, br in zip(singles, batch_fwd, batch_rev):
            self.assertEqual(s.variant, bf.variant)
            self.assertEqual(s.variant, br.variant)
            self.assertEqual(s.bucket_slot, bf.bucket_slot)
            self.assertEqual(s.bucket_slot, br.bucket_slot)
            self.assertEqual(s.salt_digest, bf.salt_digest)

    def test_trap54_stale_cache_rejected_after_domain_salt_rotation(self) -> None:
        """TRAP-54: changing domain salt invalidates stale cache and forces fresh recomputation."""
        req = RoutingRequest(
            session_id="sess_cache_1",
            domain_id="feed_dom",
            viewer=ViewerProfile("viewer_cache_42", tier="free", cohort="returning"),
            event_ts=2000,
        )
        out1 = self.router.route_session(req, use_cache=True)
        self.assertEqual(out1.cache_status, "COMPUTED_MISS")

        out_hit = self.router.route_session(req, use_cache=True)
        self.assertEqual(out_hit.cache_status, "CACHE_HIT")
        self.assertEqual(out_hit.bucket_slot, out1.bucket_slot)

        # Rotate domain salt -> domain_digest & salt_digest change.
        self.domains.update_domain_salt("feed_dom", "feed_salt_v2", expected_version=1, now_ts=2010)
        # Re-seed old stale row into cache to prove inline digest check rejects stale cache rows.
        self.store.put_routing_cache(
            session_id=req.session_id,
            domain_id=req.domain_id,
            domain_digest=out1.domain_digest,
            salt_digest=out1.salt_digest,
            killswitch_version=out1.killswitch_version,
            assigned_experiment_id=out1.experiment_id,
            assigned_variant=out1.variant,
            bucket_slot=out1.bucket_slot,
            payload=out1.to_dict(),
            now_ts=2000,
        )

        out2 = self.router.route_session(req, use_cache=True)
        self.assertEqual(out2.cache_status, "STALE_RECOMPUTED")
        self.assertNotEqual(out2.domain_digest, out1.domain_digest)
        self.assertNotEqual(out2.salt_digest, out1.salt_digest)

    def test_trap54_stale_cache_rejected_when_killswitch_version_bumps(self) -> None:
        """TRAP-54: bumping killswitch version forces cached treatment route to recompute and fallback."""
        # Find a viewer deterministically routed to treat_rank.
        chosen_req = None
        for idx in range(50):
            cand = RoutingRequest(
                session_id=f"ks_sess_{idx}",
                domain_id="feed_dom",
                viewer=ViewerProfile(f"ks_viewer_{idx}", tier="free", cohort="returning"),
                event_ts=2000,
            )
            res = self.router.route_session(cand, use_cache=True)
            if res.variant == "treat_rank":
                chosen_req = cand
                initial_res = res
                break
        self.assertIsNotNone(chosen_req)
        assert chosen_req is not None

        self.store.save_killswitch_with_lock(
            domain_id="feed_dom",
            tripped=True,
            blocked_variants=["treat_rank"],
            reason_code="BOUNCE_SPIKE",
            trigger_metric="bounce_lift",
            observed_value=0.1,
            threshold_value=0.05,
            expected_version=0,
        )
        # Note: cache row still holds killswitch_version=0 -> must be rejected as STALE_RECOMPUTED.
        post_res = self.router.route_session(chosen_req, use_cache=True)
        self.assertEqual(post_res.cache_status, "STALE_RECOMPUTED")
        self.assertEqual(post_res.raw_variant, "treat_rank")
        self.assertEqual(post_res.variant, "control")
        self.assertEqual(post_res.fallback_reason, "KILLSWITCH_BLOCKED")
        self.assertEqual(post_res.killswitch_version, 1)
        self.assertEqual(initial_res.variant, "treat_rank")

    def test_no_eligible_schedule_falls_back_to_control(self) -> None:
        req = RoutingRequest(
            session_id="outside_win",
            domain_id="feed_dom",
            viewer=ViewerProfile("viewer_out", tier="free", cohort="returning"),
            event_ts=9000,
        )
        outcome = self.router.route_session(req)
        self.assertEqual(outcome.experiment_id, "NONE")
        self.assertEqual(outcome.variant, "control")
        self.assertEqual(outcome.fallback_reason, "NO_ELIGIBLE_SCHEDULE")

    def test_bucket_distribution_roughly_balanced(self) -> None:
        reqs = [
            RoutingRequest(
                session_id=f"bal_{i}",
                domain_id="feed_dom",
                viewer=ViewerProfile(f"bal_u_{i}", tier="free", cohort="returning"),
                event_ts=2000,
            )
            for i in range(200)
        ]
        report = self.router.route_batch(reqs, use_cache=False)
        self.assertEqual(report.total_requests, 200)
        self.assertGreater(report.variant_counts.get("control", 0), 70)
        self.assertGreater(report.variant_counts.get("treat_rank", 0), 70)


if __name__ == "__main__":
    unittest.main()
