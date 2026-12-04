"""Unit tests for M4 imbalance_probe (SRM chi-square and TRAP-43 zero-pay/empty-exposure safety)."""

from __future__ import annotations

import math
import unittest

from shortplay_ab_gate.core.gate_store import GateStore
from shortplay_ab_gate.imbalance_probe import BucketObservation, ImbalanceProbeService


class TestImbalanceProbe(unittest.TestCase):
    def setUp(self) -> None:
        self.store = GateStore(":memory:")
        self.svc = ImbalanceProbeService(self.store)

    def tearDown(self) -> None:
        self.store.close()

    def test_balanced_split_reports_healthy(self) -> None:
        obs = [
            BucketObservation("control", exposures=505, bounces=45, completions=410, paid_users=40, paid_cents=12000),
            BucketObservation("treat_a", exposures=495, bounces=42, completions=412, paid_users=42, paid_cents=12600),
        ]
        res = self.svc.probe_observations("exp_bal", obs, {"control": 0.5, "treat_a": 0.5})
        self.assertFalse(res.srm_alert)
        self.assertEqual(res.status_code, "HEALTHY")
        self.assertGreater(res.p_value, 0.05)

    def test_severe_sample_ratio_mismatch_triggers_srm_alert(self) -> None:
        obs = [
            BucketObservation("control", exposures=680, bounces=50, completions=500, paid_users=50, paid_cents=15000),
            BucketObservation("treat_a", exposures=320, bounces=25, completions=240, paid_users=20, paid_cents=6000),
        ]
        res = self.svc.probe_observations("exp_srm", obs, {"control": 0.5, "treat_a": 0.5})
        self.assertTrue(res.srm_alert)
        self.assertEqual(res.status_code, "SRM_ALERT")
        self.assertLess(res.p_value, 0.001)
        self.assertGreater(res.chi_square, 100.0)

    def test_trap43_empty_exposure_slice_returns_explicit_code_without_zero_division(self) -> None:
        """TRAP-43: all-zero exposure slices must never crash with 0/0 or NaN."""
        obs = [
            BucketObservation("control", exposures=0, bounces=0, completions=0, paid_users=0, paid_cents=0),
            BucketObservation("treat_a", exposures=0, bounces=0, completions=0, paid_users=0, paid_cents=0),
        ]
        res = self.svc.probe_observations("exp_empty", obs, {"control": 0.5, "treat_a": 0.5})
        self.assertEqual(res.status_code, "EMPTY_EXPOSURE_SLICE")
        self.assertFalse(res.srm_alert)
        self.assertTrue(math.isfinite(res.chi_square))
        self.assertTrue(math.isfinite(res.p_value))
        for sl in res.slices:
            self.assertEqual(sl.slice_status, "EMPTY_EXPOSURE_SLICE")
            self.assertEqual(sl.bounce_rate, 0.0)
            self.assertEqual(sl.arppu_cents, 0.0)

    def test_trap43_zero_pay_slice_safe_arppu_and_status(self) -> None:
        """TRAP-43: exposures > 0 with paid_users == 0 returns ZERO_PAY_SLICE and finite 0.0 ARPPU."""
        obs = [
            BucketObservation("control", exposures=60, bounces=6, completions=48, paid_users=0, paid_cents=0),
            BucketObservation("treat_a", exposures=58, bounces=7, completions=45, paid_users=0, paid_cents=0),
        ]
        res = self.svc.probe_observations("exp_zpay", obs, {"control": 0.5, "treat_a": 0.5})
        self.assertFalse(res.srm_alert)
        self.assertEqual(res.status_code, "ZERO_PAY_SLICE")
        for sl in res.slices:
            self.assertEqual(sl.slice_status, "ZERO_PAY_SLICE")
            self.assertEqual(sl.pay_conversion_rate, 0.0)
            self.assertEqual(sl.arppu_cents, 0.0)

    def test_three_arm_chi_square_and_watch_event_aggregation(self) -> None:
        events = []
        for idx in range(30):
            variant = ["control", "treat_a", "treat_b"][idx % 3]
            events.append(
                {
                    "event_id": f"e_{idx}",
                    "viewer_id": f"v_{idx}",
                    "experiment_id": "exp_3arm",
                    "variant": variant,
                    "drama_id": "dr_1",
                    "episode_no": 1,
                    "event_ts": 1000 + idx,
                    "watch_seconds": 85,
                    "duration_seconds": 100,
                    "bounced": 0,
                    "paid_cents": 300 if idx % 6 == 0 else 0,
                }
            )
        self.store.ingest_watch_events(events)
        res = self.svc.probe_from_watch_events(
            "exp_3arm",
            start_ts=1000,
            end_ts=2000,
            expected_weights={"control": 1 / 3, "treat_a": 1 / 3, "treat_b": 1 / 3},
        )
        self.assertEqual(res.degrees_of_freedom, 2)
        self.assertEqual(res.total_exposures, 30)
        self.assertAlmostEqual(res.chi_square, 0.0, places=5)
        self.assertAlmostEqual(res.p_value, 1.0, places=5)


if __name__ == "__main__":
    unittest.main()
