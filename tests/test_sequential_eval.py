"""Unit tests for M5 sequential_eval (TRAP-32 Welford variance, TRAP-42 PIT covariates, mSPRT)."""

from __future__ import annotations

import math
import unittest

from shortplay_ab_gate.core.gate_store import GateStore
from shortplay_ab_gate.sequential_eval import (
    EvalConfig,
    SequentialEvalService,
    WatchRecord,
)


class TestSequentialEval(unittest.TestCase):
    def setUp(self) -> None:
        self.store = GateStore(":memory:")
        self.svc = SequentialEvalService(self.store)

    def tearDown(self) -> None:
        self.store.close()

    def test_trap32_welford_large_offset_anti_naive_stability(self) -> None:
        """TRAP-32: Welford stays accurate under 1e9 offset where naive E[X^2]-E[X]^2 collapses."""
        base = 1e9
        values = [base + 1.0, base + 2.0, base + 3.0, base + 4.0, base + 5.0]
        moments = self.svc.compute_moments(values)
        self.assertEqual(moments.count, 5)
        self.assertAlmostEqual(moments.mean, base + 3.0, places=6)
        self.assertAlmostEqual(moments.variance, 2.5, places=6)
        self.assertTrue(math.isfinite(moments.std_dev))

    def test_trap32_constant_zero_variance_sequence_no_nan_or_div_zero(self) -> None:
        """TRAP-32: constant sequences with zero variance produce finite metrics without NaN."""
        const_vals = [0.75] * 15
        moments = self.svc.compute_moments(const_vals)
        self.assertEqual(moments.variance, 0.0)
        self.assertEqual(moments.std_dev, 0.0)

        records = []
        for idx in range(12):
            records.append(WatchRecord(f"pre_c_{idx}", f"uc_{idx}", "exp_c", "control", 900 + idx, 75, 100, 0))
            records.append(WatchRecord(f"in_c_{idx}", f"uc_{idx}", "exp_c", "control", 1100 + idx, 75, 100, 0))
            records.append(WatchRecord(f"pre_t_{idx}", f"ut_{idx}", "exp_c", "treat", 900 + idx, 75, 100, 0))
            records.append(WatchRecord(f"in_t_{idx}", f"ut_{idx}", "exp_c", "treat", 1100 + idx, 75, 100, 0))

        verdict = self.svc.evaluate_records(
            "exp_c", records, launch_ts=1000, eval_end_ts=2000, treatment_variant="treat"
        )
        self.assertEqual(verdict.cuped_theta, 0.0)
        self.assertTrue(math.isfinite(verdict.always_valid_p))
        self.assertEqual(verdict.always_valid_p, 1.0)
        self.assertEqual(verdict.verdict, "INCONCLUSIVE_CONTINUE")

    def test_trap42_pit_baseline_invariant_under_post_launch_mutations(self) -> None:
        """TRAP-42: mutating post-launch records must never change Point-in-Time pre-launch covariates."""
        launch_ts = 10000
        base_records = [
            WatchRecord("pre_1", "u1", "exp_pit", "control", 9500, 80, 100, 0),
            WatchRecord("pre_2", "u2", "exp_pit", "treat", 9600, 60, 100, 0),
            WatchRecord("at_launch", "u1", "exp_pit", "control", 10000, 10, 100, 1),
            WatchRecord("post_1", "u2", "exp_pit", "treat", 10500, 99, 100, 0),
        ]
        tampered_records = [
            WatchRecord("pre_1", "u1", "exp_pit", "control", 9500, 80, 100, 0),
            WatchRecord("pre_2", "u2", "exp_pit", "treat", 9600, 60, 100, 0),
            WatchRecord("at_launch", "u1", "exp_pit", "control", 10000, 100, 100, 0),
            WatchRecord("post_1", "u2", "exp_pit", "treat", 10500, 1, 100, 1),
            WatchRecord("future_extra", "u1", "exp_pit", "control", 19000, 5, 100, 1),
        ]
        v1 = self.svc.evaluate_records(
            "exp_pit", base_records, launch_ts=launch_ts, eval_end_ts=15000, treatment_variant="treat"
        )
        v2 = self.svc.evaluate_records(
            "exp_pit", tampered_records, launch_ts=launch_ts, eval_end_ts=15000, treatment_variant="treat"
        )
        self.assertEqual(v1.baseline.viewer_baselines, v2.baseline.viewer_baselines)
        self.assertEqual(v1.baseline.pre_event_count, 2)
        self.assertEqual(v2.baseline.pre_event_count, 2)
        self.assertAlmostEqual(v1.baseline.viewer_baselines["u1"], 0.80, places=6)
        self.assertAlmostEqual(v1.baseline.viewer_baselines["u2"], 0.60, places=6)

    def test_msprt_detects_negative_degradation_stop(self) -> None:
        records = []
        for idx in range(15):
            base_score = 70 + (idx % 5) * 4
            records.append(WatchRecord(f"pc_{idx}", f"vc_{idx}", "exp_deg", "control", 900 + idx, base_score, 100, 0))
            records.append(WatchRecord(f"ic_{idx}", f"vc_{idx}", "exp_deg", "control", 1100 + idx, base_score, 100, 0))
            records.append(WatchRecord(f"pt_{idx}", f"vt_{idx}", "exp_deg", "treat_bad", 900 + idx, base_score, 100, 0))
            records.append(WatchRecord(f"it_{idx}", f"vt_{idx}", "exp_deg", "treat_bad", 1100 + idx, base_score - 35, 100, 1))

        verdict = self.svc.evaluate_records(
            "exp_deg",
            records,
            launch_ts=1000,
            eval_end_ts=2000,
            treatment_variant="treat_bad",
            config=EvalConfig(alpha=0.05, tau_sq=0.02, min_samples_per_arm=10),
        )
        self.assertEqual(verdict.verdict, "DEGRADED_STOP")
        self.assertLess(verdict.cuped_effect, -0.25)
        self.assertLess(verdict.always_valid_p, 0.01)
        self.assertGreater(verdict.cuped_theta, 0.2)

    def test_msprt_confirms_positive_ship_and_reduces_variance_via_cuped(self) -> None:
        records = []
        for idx in range(16):
            base_score = 62 + (idx % 6) * 5
            records.append(WatchRecord(f"pc_{idx}", f"vc_{idx}", "exp_win", "control", 900 + idx, base_score, 100, 0))
            records.append(WatchRecord(f"ic_{idx}", f"vc_{idx}", "exp_win", "control", 1100 + idx, base_score, 100, 0))
            records.append(WatchRecord(f"pt_{idx}", f"vt_{idx}", "exp_win", "treat_good", 900 + idx, base_score, 100, 0))
            records.append(WatchRecord(f"it_{idx}", f"vt_{idx}", "exp_win", "treat_good", 1100 + idx, min(100, base_score + 12), 100, 0))

        verdict = self.svc.evaluate_records(
            "exp_win",
            records,
            launch_ts=1000,
            eval_end_ts=2000,
            treatment_variant="treat_good",
        )
        self.assertEqual(verdict.verdict, "POSITIVE_SHIP")
        self.assertGreater(verdict.cuped_effect, 0.08)
        self.assertLess(verdict.always_valid_p, 0.05)
        self.assertLess(
            verdict.control_stats.cuped_completion.variance,
            verdict.control_stats.raw_completion.variance,
        )


if __name__ == "__main__":
    unittest.main()
