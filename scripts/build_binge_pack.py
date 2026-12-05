#!/usr/bin/env python3
"""Generate deterministic sample_data/binge_chain_pack.json for M8 binge_guard.

The pack encodes the four business traps called out in the requirement:

1. depth_activity_shift      — same distinct viewer split, treatment strategy lifts
                               episodes/viewer; episode-row SRM screams but the
                               viewer-unit probe is healthy (must NOT trip breaker).
2. heavy_tail_false_lift      — one heavy viewer's 300-episode tail drives the naive
                               row-level mSPRT to a false POSITIVE_SHIP; the capped
                               viewer-cluster band stays inconclusive.
3. viewer_threshold_gaming   — 3 treatment viewers generate 600 rows; row counts would
                               clear the sample gate but distinct viewers cannot.
4. true_viewer_effect        — a genuine lift shared across many viewers must still be
                               detected by the cluster path (no over-correction).
5. real_traffic_imbalance    — genuinely skewed distinct-viewer counts must still raise
                               SRM_ALERT (the depth exemption never hides real SRM).

Run:  python3 scripts/build_binge_pack.py
"""

from __future__ import annotations

import json
import random
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "sample_data" / "binge_chain_pack.json"

LAUNCH = 1760000000
DAY = 86400


def ev(
    event_id: str,
    viewer_id: str,
    experiment_id: str,
    variant: str,
    ts: int,
    watch: float,
    *,
    duration: float = 100.0,
    bounced: int = 0,
    paid_cents: int = 0,
    drama_id: str = "dr_unknown",
    episode_no: int = 1,
) -> dict:
    return {
        "event_id": event_id,
        "viewer_id": viewer_id,
        "experiment_id": experiment_id,
        "variant": variant,
        "drama_id": drama_id,
        "episode_no": int(episode_no),
        "event_ts": int(ts),
        "watch_seconds": round(float(watch), 2),
        "duration_seconds": float(duration),
        "bounced": int(bounced),
        "paid_cents": int(paid_cents),
    }


def scenario_depth_shift(exp: str) -> list[dict]:
    """100 vs 100 viewers; control ~1 row/viewer, treatment deep (one 270-ep tail)."""
    events: list[dict] = []
    t0 = LAUNCH + 100
    for i in range(100):
        base = 80.0 + (i % 7)
        events.append(ev(f"ds_c_{i:03d}", f"ds_cv_{i:03d}", exp, "control",
                         t0 + i * 10, base, drama_id="dr_ctrl_sitcom", episode_no=1))
        events.append(ev(f"ds_cpre_{i:03d}", f"ds_cv_{i:03d}", exp, "control",
                         LAUNCH - DAY + i * 10, base, drama_id="dr_ctrl_sitcom", episode_no=1))
    for i in range(99):
        base = 80.0 + (i % 7)
        for ep in (1, 2):
            events.append(ev(f"ds_t_{i:03d}_{ep}", f"ds_tv_{i:03d}", exp,
                             "treatment_binge_boost", t0 + 1000 + i * 20 + ep * 600,
                             base, drama_id=f"dr_deep_{i % 4}", episode_no=ep))
        events.append(ev(f"ds_tpre_{i:03d}", f"ds_tv_{i:03d}", exp,
                         "treatment_binge_boost", LAUNCH - DAY + i * 10, base,
                         drama_id=f"dr_deep_{i % 4}", episode_no=1))
    # Long-tail heavy viewer: 270 consecutive episodes inside the 24h window.
    for ep in range(1, 271):
        events.append(ev(f"ds_heavy_{ep:03d}", "ds_heavy_tail", exp,
                         "treatment_binge_boost", t0 + 5000 + ep * 300, 81.0,
                         drama_id="dr_long_tail", episode_no=ep))
    events.append(ev("ds_heavy_pre", "ds_heavy_tail", exp, "treatment_binge_boost",
                     LAUNCH - 90000, 81.0, drama_id="dr_long_tail", episode_no=1))
    return events


def scenario_heavy_tail_false_lift(exp: str) -> list[dict]:
    """30 ordinary viewers/arm + one treatment heavy viewer with a 300-ep perfect tail."""
    rnd = random.Random(20261205)
    events: list[dict] = []
    t0 = LAUNCH + 200
    n_ordinary = 30
    for i in range(n_ordinary):
        base_c = 0.80 + rnd.uniform(-0.07, 0.07)
        for j in range(2):
            ratio = min(1.0, max(0.05, base_c + rnd.uniform(-0.03, 0.03)))
            events.append(ev(f"ht_c_{i:02d}_{j}", f"ht_cv_{i:03d}", exp, "control",
                             t0 + i * 30 + j * 600, ratio * 100,
                             bounced=1 if rnd.random() < 0.05 else 0,
                             drama_id="dr_control", episode_no=j + 1))
        events.append(ev(f"ht_cpre_{i:02d}", f"ht_cv_{i:03d}", exp, "control",
                         LAUNCH - DAY + i * 10, base_c * 100,
                         drama_id="dr_control", episode_no=1))
    for i in range(n_ordinary):
        base_t = 0.80 + rnd.uniform(-0.07, 0.07)
        for j in range(2):
            ratio = min(1.0, max(0.05, base_t + rnd.uniform(-0.03, 0.03)))
            events.append(ev(f"ht_t_{i:02d}_{j}", f"ht_tv_{i:03d}", exp,
                             "treatment_heavy_tail", t0 + 2000 + i * 30 + j * 600,
                             ratio * 100, bounced=1 if rnd.random() < 0.05 else 0,
                             drama_id="dr_treatment", episode_no=j + 1))
        events.append(ev(f"ht_tpre_{i:02d}", f"ht_tv_{i:03d}", exp,
                          "treatment_heavy_tail", LAUNCH - DAY + i * 10, base_t * 100,
                          drama_id="dr_treatment", episode_no=1))
    for ep in range(1, 301):
        events.append(ev(f"ht_heavy_{ep:03d}", "ht_heavy_tail", exp,
                         "treatment_heavy_tail", t0 + 9000 + ep * 200, 99.0,
                         drama_id="dr_heavy_finale", episode_no=ep))
    events.append(ev("ht_heavy_pre", "ht_heavy_tail", exp, "treatment_heavy_tail",
                    LAUNCH - 90000, 80.0, drama_id="dr_heavy_finale", episode_no=1))
    return events


def scenario_threshold_gaming(exp: str) -> list[dict]:
    """12 control viewers vs 3 treatment viewers each logging 200 episodes."""
    events: list[dict] = []
    t0 = LAUNCH + 100
    for i in range(12):
        base = 80.0 + (i % 5) * 2
        events.append(ev(f"tg_c_{i:02d}", f"tg_cv_{i:02d}", exp, "control",
                         t0 + i * 100, base, drama_id="dr_gaming_ctrl", episode_no=1))
        events.append(ev(f"tg_cpre_{i:02d}", f"tg_cv_{i:02d}", exp, "control",
                         LAUNCH - DAY + i * 10, base, drama_id="dr_gaming_ctrl", episode_no=1))
    for i in range(3):
        for ep in range(1, 201):
            events.append(ev(f"tg_t_{i}_{ep:03d}", f"tg_tv_{i:02d}", exp,
                             "treatment_threshold_game", t0 + 500 + i * 1000 + ep * 150,
                             90.0, drama_id=f"dr_gaming_t_{i}", episode_no=ep))
        events.append(ev(f"tg_tpre_{i}", f"tg_tv_{i:02d}", exp,
                         "treatment_threshold_game", LAUNCH - DAY + i * 10, 80.0,
                         drama_id=f"dr_gaming_t_{i}", episode_no=1))
    return events


def scenario_true_effect(exp: str) -> list[dict]:
    """40 viewers/arm with a genuine +0.10 completion lift shared across clusters."""
    rnd = random.Random(777)
    events: list[dict] = []
    t0 = LAUNCH + 100
    n = 40
    for arm, variant, lift in (("c", "control", 0.0), ("t", "treatment_real_lift", 0.10)):
        for i in range(n):
            base = min(1.0, max(0.1, 0.78 + rnd.uniform(-0.06, 0.06)))
            events.append(ev(f"te_{arm}_pre_{i:03d}", f"te_{arm}v_{i:03d}", exp, variant,
                             LAUNCH - DAY + i * 10, base * 100,
                             drama_id="dr_common_baseline", episode_no=1))
            post_mu = base + lift
            rows = 1 + (i % 3)
            for ep in range(1, rows + 1):
                ratio = min(1.0, max(0.05, post_mu + rnd.uniform(-0.02, 0.02)))
                events.append(ev(f"te_{arm}_{i:03d}_{ep}", f"te_{arm}v_{i:03d}", exp, variant,
                                 t0 + i * 50 + ep * 500, ratio * 100,
                                 bounced=1 if rnd.random() < 0.03 else 0,
                                 paid_cents=300 if i % 8 == 0 else 0,
                                 drama_id=f"dr_real_{arm}", episode_no=ep))
    return events


def scenario_real_traffic_imbalance(exp: str) -> list[dict]:
    """Genuine viewer-unit SRM: 100 control vs 40 treatment viewers (one row each)."""
    events: list[dict] = []
    t0 = LAUNCH + 100
    for i in range(100):
        events.append(ev(f"ri_c_{i:03d}", f"ri_cv_{i:03d}", exp, "control",
                         t0 + i * 7, 82.0 + (i % 5), drama_id="dr_real_srm", episode_no=1))
    for i in range(40):
        events.append(ev(f"ri_t_{i:03d}", f"ri_tv_{i:03d}", exp, "treatment_real_srm",
                         t0 + 5000 + i * 7, 83.0 + (i % 5), drama_id="dr_real_srm", episode_no=1))
    return events


def main() -> None:
    pack = {
        "scenario": "binge_chain_guard_pack",
        "description": (
            "M8 binge_guard 陷阱包：连刷深度导致的行级伪 SRM、高活长尾扭曲序贯、"
            "集数凑放量门槛、真效应检出与真实观众失配仍告警。"
        ),
        "launch_ts": LAUNCH,
        "eval_end_ts": LAUNCH + DAY,
        "domain": {
            "domain_id": "binge_guard_domain",
            "parent_domain_id": None,
            "layer_name": "shortplay_theater",
            "traffic_slots": 10000,
            "salt": "salt_binge_guard_01",
            "metadata": {"owner": "growth-eval", "note": "binge-aware gate demo"},
        },
        "schedule": {
            "experiment_id": "exp_binge_depth_shift",
            "domain_id": "binge_guard_domain",
            "treatment_weights": {"control": 0.5, "treatment_binge_boost": 0.5},
            "target_tiers": ["free", "trial", "vip_silver", "vip_gold"],
            "target_cohorts": ["new_7d", "returning", "dormant"],
            "start_ts": LAUNCH,
            "end_ts": LAUNCH + DAY,
            "salt": "salt_exp_binge_depth_01",
        },
        "scenarios": {
            "depth_activity_shift": {
                "title": "策略拉升追剧集数：活跃增量不得冒充流量失衡",
                "experiment_id": "exp_binge_depth_shift",
                "launch_ts": LAUNCH,
                "eval_end_ts": LAUNCH + DAY,
                "treatment_variant": "treatment_binge_boost",
                "expected_weights": {"control": 0.5, "treatment_binge_boost": 0.5},
                "expected": {
                    "probe_status": "ACTIVITY_DEPTH_SHIFT",
                    "srm_alert": False,
                    "docket_decision": "HOLD_MONITOR",
                    "killswitch_tripped": False,
                },
                "watch_events": scenario_depth_shift("exp_binge_depth_shift"),
            },
            "heavy_tail_false_lift": {
                "title": "少数高活观众 300 集长尾不得让序贯结论失真",
                "experiment_id": "exp_binge_heavy_tail",
                "launch_ts": LAUNCH,
                "eval_end_ts": LAUNCH + DAY,
                "treatment_variant": "treatment_heavy_tail",
                "expected_weights": {"control": 0.5, "treatment_heavy_tail": 0.5},
                "expected": {
                    "cluster_verdict": "INCONCLUSIVE_CONTINUE",
                    "naive_row_verdict": "POSITIVE_SHIP",
                },
                "watch_events": scenario_heavy_tail_false_lift("exp_binge_heavy_tail"),
            },
            "viewer_threshold_gaming": {
                "title": "600 行集记录不能替 3 个观众凑够放量门槛",
                "experiment_id": "exp_binge_threshold_game",
                "launch_ts": LAUNCH,
                "eval_end_ts": LAUNCH + DAY,
                "treatment_variant": "treatment_threshold_game",
                "expected_weights": {"control": 0.5, "treatment_threshold_game": 0.5},
                "expected": {
                    "probe_status": "INSUFFICIENT_EXPOSURES",
                    "cluster_verdict": "INSUFFICIENT_DATA",
                },
                "watch_events": scenario_threshold_gaming("exp_binge_threshold_game"),
            },
            "true_viewer_effect": {
                "title": "跨多数观众的真实正向提升仍须被簇检验检出",
                "experiment_id": "exp_binge_true_effect",
                "launch_ts": LAUNCH,
                "eval_end_ts": LAUNCH + DAY,
                "treatment_variant": "treatment_real_lift",
                "expected_weights": {"control": 0.5, "treatment_real_lift": 0.5},
                "expected": {
                    "probe_status": "HEALTHY",
                    "cluster_verdict": "POSITIVE_SHIP",
                },
                "watch_events": scenario_true_effect("exp_binge_true_effect"),
            },
            "real_traffic_imbalance": {
                "title": "观众单位真实失配不得被深度豁免掩盖",
                "experiment_id": "exp_binge_real_srm",
                "launch_ts": LAUNCH,
                "eval_end_ts": LAUNCH + DAY,
                "treatment_variant": "treatment_real_srm",
                "expected_weights": {"control": 0.5, "treatment_real_srm": 0.5},
                "expected": {
                    "probe_status": "SRM_ALERT",
                    "srm_alert": True,
                },
                "watch_events": scenario_real_traffic_imbalance("exp_binge_real_srm"),
            },
        },
    }
    OUT.write_text(json.dumps(pack, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    total = sum(len(s["watch_events"]) for s in pack["scenarios"].values())
    print(f"Wrote {OUT.relative_to(ROOT)}: {len(pack['scenarios'])} scenarios, {total} watch events")


if __name__ == "__main__":
    main()
