"""Unit tests for M1 domain_partition (TRAP-20 cycle detection, TRAP-26 optimistic locking)."""

from __future__ import annotations

import unittest

from shortplay_ab_gate.core.gate_store import GateStore, OptimisticLockConflict
from shortplay_ab_gate.domain_partition import (
    DomainCycleError,
    DomainPartitionService,
    DomainSpec,
    DomainValidationError,
)


class TestDomainPartition(unittest.TestCase):
    def setUp(self) -> None:
        self.store = GateStore(":memory:")
        self.svc = DomainPartitionService(self.store)

    def tearDown(self) -> None:
        self.store.close()

    def _baseline_specs(self) -> list[DomainSpec]:
        return [
            DomainSpec("theater_root", None, "root_layer", 10000, "salt_root_1"),
            DomainSpec("feed_rank", "theater_root", "feed_layer", 6000, "salt_feed_1"),
            DomainSpec("cold_start", "theater_root", "cs_layer", 4000, "salt_cs_1"),
            DomainSpec("feed_rerank", "feed_rank", "rerank_layer", 3000, "salt_rr_1"),
        ]

    def test_publish_valid_dag_topology_and_ancestors(self) -> None:
        receipt = self.svc.publish_topology(self._baseline_specs(), now_ts=1760000000)
        self.assertEqual(receipt.topology.roots, ["theater_root"])
        self.assertEqual(receipt.topology.depth_by_domain["theater_root"], 0)
        self.assertEqual(receipt.topology.depth_by_domain["feed_rank"], 1)
        self.assertEqual(receipt.topology.depth_by_domain["feed_rerank"], 2)
        self.assertAlmostEqual(receipt.topology.slot_utilization_by_parent["theater_root"], 1.0)
        chain = [n.domain_id for n in self.svc.ancestor_chain("feed_rerank")]
        self.assertEqual(chain, ["theater_root", "feed_rank", "feed_rerank"])

    def test_trap20_detects_cyclic_domain_inheritance_with_path(self) -> None:
        """TRAP-20: circular parent-child domain references must fail with explicit cycle path."""
        cyclic = [
            DomainSpec("dom_a", "dom_c", "layer_a", 2000, "sa"),
            DomainSpec("dom_b", "dom_a", "layer_b", 2000, "sb"),
            DomainSpec("dom_c", "dom_b", "layer_c", 2000, "sc"),
        ]
        diag = self.svc.inspect_cycles(cyclic)
        self.assertTrue(diag.has_cycle)
        self.assertEqual(diag.cycle_path[0], diag.cycle_path[-1])
        self.assertGreaterEqual(len(diag.cycle_path), 4)

        with self.assertRaises(DomainCycleError) as ctx:
            self.svc.publish_topology(cyclic)
        self.assertEqual(ctx.exception.cycle_path[0], ctx.exception.cycle_path[-1])
        self.assertIn("dom_a", ctx.exception.cycle_path)

    def test_trap20_rejects_reparenting_into_cycle(self) -> None:
        """TRAP-20: mutating an existing domain parent to introduce a cycle is rejected."""
        self.svc.publish_topology(self._baseline_specs(), now_ts=1760000000)
        with self.assertRaises(DomainCycleError):
            self.svc.update_domain_parent("feed_rank", "feed_rerank", expected_version=1)

    def test_trap26_optimistic_lock_rejects_stale_salt_update(self) -> None:
        """TRAP-26: stale expected_version must be rejected with OptimisticLockConflict."""
        self.svc.publish_topology(self._baseline_specs(), now_ts=1760000000)
        updated = self.svc.update_domain_salt(
            "feed_rank", "salt_feed_2", expected_version=1, now_ts=1760000100
        )
        self.assertEqual(updated.lock_version, 2)
        self.assertEqual(updated.salt, "salt_feed_2")

        with self.assertRaises(OptimisticLockConflict) as ctx:
            self.svc.update_domain_salt("feed_rank", "salt_stale", expected_version=1)
        self.assertEqual(ctx.exception.expected, 1)
        self.assertEqual(ctx.exception.actual, 2)

    def test_traffic_slot_overflow_rejected(self) -> None:
        bad_specs = [
            DomainSpec("root", None, "root_layer", 5000, "sr"),
            DomainSpec("child_1", "root", "l1", 3000, "s1"),
            DomainSpec("child_2", "root", "l2", 3000, "s2"),
        ]
        with self.assertRaises(DomainValidationError):
            self.svc.publish_topology(bad_specs)

    def test_salt_rotation_invalidates_cache_and_logs_propagation(self) -> None:
        self.svc.publish_topology(self._baseline_specs(), now_ts=1760000000)
        self.store.put_routing_cache(
            session_id="s1",
            domain_id="feed_rank",
            domain_digest="old_d",
            salt_digest="old_s",
            killswitch_version=0,
            assigned_experiment_id="exp_1",
            assigned_variant="control",
            bucket_slot=100,
            payload={"variant": "control"},
            now_ts=1760000010,
        )
        self.svc.update_domain_salt("feed_rank", "salt_rotated", expected_version=1, now_ts=1760000020)
        self.assertIsNone(self.store.get_routing_cache("s1", "feed_rank"))
        events = self.store.list_propagations("feed_rank")
        self.assertTrue(any(e["event_kind"] == "DOMAIN_SALT_UPDATED" for e in events))


if __name__ == "__main__":
    unittest.main()
