"""Command-line interface for shortplay_ab_gate (demo, degraded, route, evaluate, killswitch, docket)."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from .audience_filter import AudienceFilterService, ExperimentSchedule, ViewerProfile
from .binge_guard import BingeGuardService
from .core.gate_store import GateStore, OptimisticLockConflict, load_policy_config
from .domain_partition import DomainCycleError, DomainPartitionService, DomainSpec
from .imbalance_probe import BucketObservation, ImbalanceProbeService
from .killswitch_engine import KillswitchService
from .rollout_docket import RolloutDocketService
from .salt_router import RoutingRequest, SaltRouterService
from .sequential_eval import SequentialEvalService, WatchRecord


def _sample_data_dir() -> Path:
    return Path(__file__).resolve().parents[2] / "sample_data"


def _load_json(filename: str) -> dict[str, Any]:
    path = _sample_data_dir() / filename
    return json.loads(path.read_text(encoding="utf-8"))


def run_demo_scenario(db_path: str = ":memory:") -> dict[str, Any]:
    """Run baseline healthy rollout + negative bounce regression killswitch demonstration."""
    store = GateStore(db_path)
    try:
        policy = load_policy_config()
        docket_svc = RolloutDocketService(store, policy=policy)
        baseline_data = _load_json("theater_domains_baseline.json")
        normal_data = _load_json("watch_sessions_normal.json")
        regression_data = _load_json("bounce_regression_pack.json")

        domains = [DomainSpec.from_dict(d) for d in baseline_data["domains"]]
        publish_receipt = docket_svc.domains.publish_topology(domains, now_ts=1759990000)

        schedules = [ExperimentSchedule.from_dict(s) for s in baseline_data["schedules"]]
        schedule_audits = docket_svc.audience.register_schedules(schedules)

        # Route baseline viewers twice to verify deterministic routing and cache hits.
        viewers = [ViewerProfile.from_dict(v) for v in normal_data["viewers"][:6]]
        requests = [
            RoutingRequest(
                session_id=f"demo_sess_{v.viewer_id}",
                domain_id="feed_rank_domain",
                viewer=v,
                event_ts=1760005000,
            )
            for v in viewers
        ]
        first_batch = docket_svc.router.route_batch(requests, use_cache=True)
        second_batch = docket_svc.router.route_batch(requests, use_cache=True)

        # Ingest normal watch events and issue healthy rollout docket.
        docket_svc.evaluator.ingest_watch_logs(normal_data["watch_events"])
        healthy_report = docket_svc.evaluate_and_issue_docket(
            domain_id=normal_data["domain_id"],
            experiment_id=normal_data["experiment_id"],
            launch_ts=int(normal_data["launch_ts"]),
            eval_end_ts=int(normal_data["eval_end_ts"]),
            sample_viewers=viewers[:3],
            now_ts=1760040000,
        )

        # Ingest bounce regression pack and verify automatic killswitch stop-loss.
        docket_svc.evaluator.ingest_watch_logs(regression_data["watch_events"])
        coldstart_viewers = [
            ViewerProfile(viewer_id=f"cs_probe_{i}", tier="free", cohort="new_7d")
            for i in range(1, 5)
        ]
        regression_report = docket_svc.evaluate_and_issue_docket(
            domain_id=regression_data["domain_id"],
            experiment_id=regression_data["experiment_id"],
            launch_ts=int(regression_data["launch_ts"]),
            eval_end_ts=int(regression_data["eval_end_ts"]),
            sample_viewers=coldstart_viewers,
            now_ts=1760045000,
        )

        return {
            "mode": "demo",
            "db_journal_mode": store.journal_mode(),
            "published_domains": publish_receipt.published_domains,
            "schedule_audit_domains": {k: v.to_dict() for k, v in schedule_audits.items()},
            "routing_first_pass": first_batch.cache_status_counts,
            "routing_second_pass": second_batch.cache_status_counts,
            "healthy_docket": healthy_report.docket.to_dict(),
            "healthy_verification": healthy_report.verification.to_dict(),
            "regression_docket": regression_report.docket.to_dict(),
            "regression_post_routes": regression_report.post_gate_sample_routes,
            "regression_propagation_count": len(regression_report.propagation_trail),
        }
    finally:
        store.close()


def run_degraded_scenario(db_path: str = ":memory:") -> dict[str, Any]:
    """Run dirty/degraded scenarios covering cycles, overlaps, zero-pay, PIT leakage, locks, and stale cache."""
    store = GateStore(db_path)
    try:
        policy = load_policy_config()
        domain_svc = DomainPartitionService(store)
        audience_svc = AudienceFilterService(store, policy=policy)
        router_svc = SaltRouterService(store, audience_service=audience_svc, policy=policy)
        probe_svc = ImbalanceProbeService(store, policy=policy)
        eval_svc = SequentialEvalService(store, policy=policy)

        baseline_data = _load_json("theater_domains_baseline.json")
        degraded_data = _load_json("degraded_edge_scenarios.json")

        # 1. Cyclic domain graph detection (TRAP-20).
        cyclic_specs = [DomainSpec.from_dict(d) for d in degraded_data["cyclic_domains"]]
        cycle_caught: dict[str, Any] = {"detected": False, "cycle_path": []}
        try:
            domain_svc.publish_topology(cyclic_specs)
        except DomainCycleError as exc:
            cycle_caught = {"detected": True, "cycle_path": exc.cycle_path, "error": str(exc)}

        # Publish valid baseline domains for remaining scenarios.
        valid_specs = [DomainSpec.from_dict(d) for d in baseline_data["domains"]]
        domain_svc.publish_topology(valid_specs, now_ts=1759990000)

        # 2. Overlapping schedule conflict marking (TRAP-25).
        overlap_scheds = [
            ExperimentSchedule.from_dict(s) for s in degraded_data["overlapping_schedules"]
        ]
        overlap_summary = audience_svc.register_schedules(overlap_scheds)["paywall_teaser_domain"]

        # 3. Empty exposure & zero-pay bucket safety (TRAP-43).
        zp_pack = degraded_data["zero_pay_and_empty_buckets"]
        empty_obs = [BucketObservation.from_dict(o) for o in zp_pack["empty_observations"]]
        zero_pay_obs = [BucketObservation.from_dict(o) for o in zp_pack["zero_pay_observations"]]
        empty_probe = probe_svc.probe_observations(
            "exp_empty_slice", empty_obs, zp_pack["expected_weights"]
        )
        zero_pay_probe = probe_svc.probe_observations(
            "exp_zero_pay_slice", zero_pay_obs, zp_pack["expected_weights"]
        )

        # 4. Point-in-Time pre-launch baseline immunity against post-launch tampering (TRAP-42).
        pit_events = [WatchRecord.from_dict(e) for e in degraded_data["future_leakage_watch_events"]]
        eval_svc.ingest_watch_logs(degraded_data["future_leakage_watch_events"][:2])
        baseline_before = eval_svc.inspect_pit_baseline("exp_pit_guard", launch_ts=1760000000)
        eval_svc.ingest_watch_logs([degraded_data["future_leakage_watch_events"][2]])
        baseline_after = eval_svc.inspect_pit_baseline("exp_pit_guard", launch_ts=1760000000)
        pit_invariant = baseline_before.viewer_baselines == baseline_after.viewer_baselines

        # 5. Stale optimistic lock rejection (TRAP-26) + salt rotation cache invalidation (TRAP-54).
        valid_scheds = [ExperimentSchedule.from_dict(s) for s in baseline_data["schedules"]]
        audience_svc.register_schedules(valid_scheds)
        probe_req = RoutingRequest(
            session_id="degraded_cache_sess",
            domain_id="feed_rank_domain",
            viewer=ViewerProfile(viewer_id="vw_cache_01", tier="free", cohort="returning"),
            event_ts=1760005000,
        )
        route_v1 = router_svc.route_session(probe_req, use_cache=True)
        stale_lock_rejected = False
        try:
            domain_svc.update_domain_salt("feed_rank_domain", "stale_salt", expected_version=99)
        except OptimisticLockConflict:
            stale_lock_rejected = True

        updated_domain = domain_svc.update_domain_salt(
            "feed_rank_domain", "rotated_salt_v2", expected_version=1, now_ts=1760005100
        )
        # Re-insert a stale cache row manually to prove inline digest check rejects stale cache.
        store.put_routing_cache(
            session_id=probe_req.session_id,
            domain_id=probe_req.domain_id,
            domain_digest=route_v1.domain_digest,
            salt_digest=route_v1.salt_digest,
            killswitch_version=route_v1.killswitch_version,
            assigned_experiment_id=route_v1.experiment_id,
            assigned_variant=route_v1.variant,
            bucket_slot=route_v1.bucket_slot,
            payload=route_v1.to_dict(),
            now_ts=1760005000,
        )
        route_v2 = router_svc.route_session(probe_req, use_cache=True)

        return {
            "mode": "degraded",
            "cycle_detection": cycle_caught,
            "overlap_audit": overlap_summary.to_dict(),
            "empty_exposure_probe": empty_probe.to_dict(),
            "zero_pay_probe": zero_pay_probe.to_dict(),
            "pit_baseline_invariant": pit_invariant,
            "pit_records_checked": len(pit_events),
            "stale_optimistic_lock_rejected": stale_lock_rejected,
            "rotated_domain_version": updated_domain.lock_version,
            "stale_cache_outcome": {
                "cache_status": route_v2.cache_status,
                "old_salt_digest": route_v1.salt_digest,
                "new_salt_digest": route_v2.salt_digest,
            },
        }
    finally:
        store.close()


def run_binge_scenario(db_path: str = ":memory:") -> dict[str, Any]:
    """Run the M8 binge-chain guard pack: trap scenarios, rerun consistency, and docket.

    For every packed scenario the pure BingeGuard pipeline is executed twice
    (original order vs reversed batch) and the full report dictionaries plus SHA-256
    fingerprints must match. The flagship depth-activity-shift scenario additionally
    goes through the real RolloutDocketService on two independent stores to prove the
    published docket decision and receipt hash are rerun-stable.
    """
    pack = _load_json("binge_chain_pack.json")
    guard = BingeGuardService(policy=load_policy_config())
    scenario_results: dict[str, Any] = {}
    all_rerun_consistent = True

    for name, scenario in pack["scenarios"].items():
        report = guard.analyze_payload(scenario)
        reversed_payload = dict(scenario)
        reversed_payload["watch_events"] = list(reversed(scenario["watch_events"]))
        rerun = guard.analyze_payload(reversed_payload)
        dict_identical = report.to_dict() == rerun.to_dict()
        fingerprint_identical = report.fingerprint == rerun.fingerprint
        rerun_consistent = dict_identical and fingerprint_identical
        all_rerun_consistent = all_rerun_consistent and rerun_consistent

        expected = scenario.get("expected", {})
        expectation_checks: dict[str, bool] = {}
        if "probe_status" in expected:
            expectation_checks["probe_status"] = report.probe.status_code == expected["probe_status"]
        if "srm_alert" in expected:
            expectation_checks["srm_alert"] = report.probe.srm_alert == bool(expected["srm_alert"])
        if "cluster_verdict" in expected:
            expectation_checks["cluster_verdict"] = report.verdict.verdict == expected["cluster_verdict"]
        if "naive_row_verdict" in expected and report.naive_verdict is not None:
            expectation_checks["naive_row_verdict"] = (
                report.naive_verdict.verdict == expected["naive_row_verdict"]
            )

        scenario_results[name] = {
            "title": scenario.get("title", ""),
            "event_count": len(scenario["watch_events"]),
            "fingerprint": report.fingerprint,
            "probe_status": report.probe.status_code,
            "srm_alert": report.probe.srm_alert,
            "activity_depth_shift": report.probe.activity_shift.shift_detected,
            "depth_ratio": round(report.probe.activity_shift.depth_ratio, 4),
            "traffic_srm": {
                "status": report.probe.traffic_srm.status_code,
                "chi_square": round(report.probe.traffic_srm.chi_square, 6),
                "p_value": round(report.probe.traffic_srm.p_value, 8),
                "viewer_total": report.probe.traffic_srm.total_exposures,
            },
            "record_srm": {
                "chi_square": round(report.probe.record_srm.chi_square, 6),
                "p_value": round(report.probe.record_srm.p_value, 8),
                "row_total": report.probe.record_srm.total_exposures,
            },
            "cluster_verdict": report.verdict.verdict,
            "cluster_effect": round(report.verdict.cuped_effect, 6),
            "cluster_p_value": round(report.verdict.always_valid_p, 8),
            "cluster_ci": [round(report.verdict.ci_low, 6), round(report.verdict.ci_high, 6)],
            "naive_row_verdict": report.naive_verdict.verdict if report.naive_verdict else None,
            "arm_viewers": {v: p.viewer_count for v, p in sorted(report.arms.items())},
            "arm_episode_rows": {v: p.episode_count for v, p in sorted(report.arms.items())},
            "chain_count": len(report.chains),
            "rerun_dict_identical": dict_identical,
            "rerun_fingerprint_identical": fingerprint_identical,
            "expectation_checks": expectation_checks,
            "expectations_met": all(expectation_checks.values()) if expectation_checks else True,
        }

    # Full publish-order entry for the flagship depth-shift scenario.
    flagship = pack["scenarios"]["depth_activity_shift"]
    docket_store = GateStore(db_path)
    try:
        docket_svc = RolloutDocketService(docket_store)
        docket_svc.domains.publish_topology(
            [DomainSpec.from_dict(pack["domain"])], now_ts=1759990000
        )
        docket_svc.audience.register_schedules([ExperimentSchedule.from_dict(pack["schedule"])])
        docket_svc.evaluator.ingest_watch_logs(flagship["watch_events"])
        report1 = docket_svc.evaluate_and_issue_docket(
            domain_id=pack["domain"]["domain_id"],
            experiment_id=flagship["experiment_id"],
            launch_ts=int(flagship["launch_ts"]),
            eval_end_ts=int(flagship["eval_end_ts"]),
            now_ts=1760040000,
        )
        docket_summary_1 = {
            "docket_id": report1.docket.docket_id,
            "decision": report1.docket.decision,
            "srm_status": report1.docket.srm_status,
            "eval_verdict": report1.docket.eval_verdict,
            "receipt_hash": report1.docket.receipt_hash,
            "receipt_valid": report1.verification.valid,
            "killswitch_tripped": docket_svc.killswitch.get_state(pack["domain"]["domain_id"]).tripped,
            "binge_fingerprint": report1.binge_report["fingerprint"] if report1.binge_report else None,
        }
    finally:
        docket_store.close()

    # Independent store + reversed batch must reproduce the exact docket business result.
    rerun_store = GateStore(":memory:")
    try:
        rerun_svc = RolloutDocketService(rerun_store)
        rerun_svc.domains.publish_topology(
            [DomainSpec.from_dict(pack["domain"])], now_ts=1759990000
        )
        rerun_svc.audience.register_schedules([ExperimentSchedule.from_dict(pack["schedule"])])
        rerun_svc.evaluator.ingest_watch_logs(list(reversed(flagship["watch_events"])))
        report2 = rerun_svc.evaluate_and_issue_docket(
            domain_id=pack["domain"]["domain_id"],
            experiment_id=flagship["experiment_id"],
            launch_ts=int(flagship["launch_ts"]),
            eval_end_ts=int(flagship["eval_end_ts"]),
            now_ts=1760040000,
        )
        docket_rerun_consistent = (
            report2.docket.decision == docket_summary_1["decision"]
            and report2.docket.srm_status == docket_summary_1["srm_status"]
            and report2.docket.eval_verdict == docket_summary_1["eval_verdict"]
            and report2.docket.receipt_hash == docket_summary_1["receipt_hash"]
            and (report2.binge_report["fingerprint"] == docket_summary_1["binge_fingerprint"])
        )
    finally:
        rerun_store.close()

    all_expectations_met = all(s["expectations_met"] for s in scenario_results.values())
    return {
        "mode": "binge",
        "pack": pack["scenario"],
        "scenario_count": len(scenario_results),
        "scenarios": scenario_results,
        "all_rerun_consistent": all_rerun_consistent,
        "all_expectations_met": all_expectations_met,
        "flagship_docket": docket_summary_1,
        "flagship_docket_rerun_consistent": docket_rerun_consistent,
    }


def _bootstrap_if_empty(store: GateStore) -> None:
    if store.list_domain_nodes():
        return
    baseline = _load_json("theater_domains_baseline.json")
    normal = _load_json("watch_sessions_normal.json")
    DomainPartitionService(store).publish_topology(
        [DomainSpec.from_dict(d) for d in baseline["domains"]], now_ts=1759990000
    )
    AudienceFilterService(store).register_schedules(
        [ExperimentSchedule.from_dict(s) for s in baseline["schedules"]]
    )
    SequentialEvalService(store).ingest_watch_logs(normal["watch_events"])


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="shortplay_ab_gate",
        description="短剧剧场推荐实验分层路由与负向指标熔断引擎 CLI",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_demo = sub.add_parser("demo", help="运行标准放量与负向退化止损端到端演示")
    p_demo.add_argument("--db", default=":memory:", help="SQLite 数据库路径")

    p_deg = sub.add_parser("degraded", help="运行循环域、排期重叠、全零付费与防穿越异常降级压测")
    p_deg.add_argument("--db", default=":memory:", help="SQLite 数据库路径")

    p_binge = sub.add_parser(
        "binge",
        help="运行连刷多集感知闸门陷阱包：双轨 SRM、簇序贯置信带、放量门槛与重跑一致性",
    )
    p_binge.add_argument("--db", default=":memory:", help="发布单演示使用的 SQLite 数据库路径")

    p_route = sub.add_parser("route", help="执行单个剧场会话的互斥域确定性分流")
    p_route.add_argument("--db", default=":memory:")
    p_route.add_argument("--domain", required=True)
    p_route.add_argument("--viewer", required=True)
    p_route.add_argument("--tier", default="free")
    p_route.add_argument("--cohort", default="returning")
    p_route.add_argument("--ts", type=int, default=1760005000)

    p_eval = sub.add_parser("evaluate", help="执行实验 SRM 与 PIT mSPRT 序贯评估")
    p_eval.add_argument("--db", default=":memory:")
    p_eval.add_argument("--experiment", required=True)
    p_eval.add_argument("--launch-ts", type=int, default=1760000000)
    p_eval.add_argument("--end-ts", type=int, default=1760086400)

    p_ks = sub.add_parser("killswitch", help="查询、手动触发或重置实验域熔断开关")
    p_ks.add_argument("--db", default=":memory:")
    p_ks.add_argument("--domain", required=True)
    p_ks.add_argument("--action", choices=["status", "trip", "reset"], default="status")
    p_ks.add_argument("--expected-version", type=int, default=0)
    p_ks.add_argument("--reason", default="MANUAL_STOP_LOSS")
    p_ks.add_argument("--blocked-variants", default="*")

    p_dk = sub.add_parser("docket", help="签发或查询实验放量与止损熔断案卷")
    p_dk.add_argument("--db", default=":memory:")
    p_dk.add_argument("--domain", required=True)
    p_dk.add_argument("--experiment", default="")
    p_dk.add_argument("--launch-ts", type=int, default=1760000000)
    p_dk.add_argument("--end-ts", type=int, default=1760086400)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.command == "demo":
        payload = run_demo_scenario(db_path=args.db)
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return 0

    if args.command == "degraded":
        payload = run_degraded_scenario(db_path=args.db)
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return 0

    if args.command == "binge":
        payload = run_binge_scenario(db_path=args.db)
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return 0

    store = GateStore(args.db)
    try:
        _bootstrap_if_empty(store)
        if args.command == "route":
            req = RoutingRequest(
                session_id=f"cli_{args.viewer}_{args.ts}",
                domain_id=args.domain,
                viewer=ViewerProfile(
                    viewer_id=args.viewer, tier=args.tier, cohort=args.cohort
                ),
                event_ts=args.ts,
            )
            outcome = SaltRouterService(store).route_session(req)
            print(json.dumps(outcome.to_dict(), ensure_ascii=False, indent=2))
            return 0

        if args.command == "evaluate":
            srm = ImbalanceProbeService(store).probe_from_watch_events(
                args.experiment, start_ts=args.launch_ts, end_ts=args.end_ts
            )
            seq = SequentialEvalService(store).evaluate_experiment(
                args.experiment, launch_ts=args.launch_ts, eval_end_ts=args.end_ts
            )
            print(
                json.dumps(
                    {"srm": srm.to_dict(), "sequential": seq.to_dict()},
                    ensure_ascii=False,
                    indent=2,
                )
            )
            return 0

        if args.command == "killswitch":
            ks_svc = KillswitchService(store)
            if args.action == "status":
                out = ks_svc.get_state(args.domain).to_dict()
            elif args.action == "trip":
                variants = [v.strip() for v in args.blocked_variants.split(",") if v.strip()]
                out = ks_svc.trip_manual(
                    args.domain,
                    blocked_variants=variants,
                    reason_code=args.reason,
                    expected_version=args.expected_version,
                ).to_dict()
            else:
                out = ks_svc.reset_killswitch(
                    args.domain, expected_version=args.expected_version
                ).to_dict()
            print(json.dumps(out, ensure_ascii=False, indent=2))
            return 0

        if args.command == "docket":
            dk_svc = RolloutDocketService(store)
            if args.experiment:
                report = dk_svc.evaluate_and_issue_docket(
                    domain_id=args.domain,
                    experiment_id=args.experiment,
                    launch_ts=args.launch_ts,
                    eval_end_ts=args.end_ts,
                )
                print(json.dumps(report.to_dict(), ensure_ascii=False, indent=2))
            else:
                dockets = [d.to_dict() for d in dk_svc.list_dockets(domain_id=args.domain)]
                print(json.dumps({"dockets": dockets}, ensure_ascii=False, indent=2))
            return 0
    finally:
        store.close()
    return 1


if __name__ == "__main__":
    sys.exit(main())
