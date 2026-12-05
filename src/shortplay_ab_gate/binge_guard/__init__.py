"""M8 binge_guard: 连刷多集感知的观众簇采样、双轨 SRM 与确定性序贯闸门。

Public facade:

- :class:`BingeGuardService` — 串联链切分 / 观众簇封顶加权 / 双轨 SRM / 簇 mSPRT；
- :class:`BingeGuardConfig` — 阈值策略；
- :class:`BingeGateReport` / :class:`BingeAwareProbeResult` /
  :class:`BingeArmProfile` / :class:`ViewerCluster` / :class:`BingeChain` — 契约；
- :func:`build_binge_chains` — 纯函数连刷链切分；
- :func:`evaluate_depth_aware_probe` — 观众单位 vs 行单位 SRM 分解。
"""

from .chain_builder import build_binge_chains, chains_by_viewer, sort_records_deterministic
from .cluster_aggregator import aggregate_arm_profiles, build_cluster_verdict
from .contracts import (
    ACTIVITY_DEPTH_SHIFT,
    BingeArmProfile,
    BingeAwareProbeResult,
    BingeChain,
    BingeGateReport,
    BingeGuardConfig,
    DepthArmStat,
    ViewerCluster,
)
from .depth_srm import (
    evaluate_depth_aware_probe,
    row_level_bucket_observations,
    viewer_level_bucket_observations,
)
from .service import BingeGuardService, canonical_json, digest_records

__all__ = [
    "ACTIVITY_DEPTH_SHIFT",
    "BingeArmProfile",
    "BingeAwareProbeResult",
    "BingeChain",
    "BingeGateReport",
    "BingeGuardConfig",
    "BingeGuardService",
    "DepthArmStat",
    "ViewerCluster",
    "build_binge_chains",
    "chains_by_viewer",
    "sort_records_deterministic",
    "aggregate_arm_profiles",
    "build_cluster_verdict",
    "evaluate_depth_aware_probe",
    "row_level_bucket_observations",
    "viewer_level_bucket_observations",
    "canonical_json",
    "digest_records",
]
