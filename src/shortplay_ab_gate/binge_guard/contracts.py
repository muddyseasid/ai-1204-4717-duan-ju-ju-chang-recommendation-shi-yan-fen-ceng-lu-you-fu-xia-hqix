"""M8 binge_guard: 连刷（多集 binge-watching）感知的样本单位与去偏闸门。

核心立场：
- 分流/随机化单位是 ``viewer_id``（盐值分桶键也是 viewer_id），SRM 必须按
  「去重观众数」计数，播剧记录行数只是活动量（深度），不能充当流量样本；
- 剧目 ``drama_id`` 与集号 ``episode_no`` 参与连刷链切分，识别同一观众同一剧
  目的连续集长尾；
- 观众簇（viewer cluster）是序贯检验的独立单位，单观众贡献通过
  ``min(episode_rows, cap)`` 封顶加权，既保留追剧深度差异，又不让少数高活
  观众的长尾连刷放大普通波动或凑够放量门槛；
- 全部归约按稳定键排序、无随机采样，同一批记录任意输入顺序重跑得到逐值一致
  的探针、置信带与业务指纹。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, TYPE_CHECKING

from ..sequential_eval.contracts import SequentialVerdict

if TYPE_CHECKING:
    from ..imbalance_probe.contracts import SRMProbeResult

#: 行级记录失衡但观众单位流量均衡，且可由追剧深度上升解释（非流量失配，不熔断）。
ACTIVITY_DEPTH_SHIFT = "ACTIVITY_DEPTH_SHIFT"
#: 观众单位（随机化单位）卡方仍显著 -> 真实流量失配，维持 SRM_ALERT 熔断语义。
SRM_ALERT = "SRM_ALERT"


@dataclass(frozen=True)
class BingeGuardConfig:
    """连刷去偏闸门的全部可调阈值（来自 gate_policy.json，缺省值自洽）。"""

    alpha: float = 0.05
    tau_sq: float = 0.015
    srm_alpha: float = 0.001
    min_srm_viewers_total: int = 20
    min_srm_record_rows: int = 20
    min_viewers_per_arm: int = 10
    control_variant: str = "control"
    max_bounce_lift: float = 0.05
    completion_threshold: float = 0.75
    #: 单个观众在臂内加权时最多计多少集当量（长尾封顶）。
    max_episodes_per_viewer: int = 8
    #: 单观众集数超过该值标记为高活（长尾）观众。
    heavy_viewer_episodes: int = 20
    #: 处理组/对照组人均集数比达到该倍数才把行级失衡归类为活动深度迁移。
    depth_shift_ratio: float = 1.25
    #: 连刷链时间切分间隔（秒）；None 表示仅按剧目+连续集号切链。
    chain_gap_seconds: int | None = None

    @classmethod
    def from_policy(cls, policy: dict[str, Any] | None) -> "BingeGuardConfig":
        p = policy or {}
        gap = p.get("binge_chain_gap_seconds", None)
        return cls(
            alpha=float(p.get("sequential_alpha", 0.05)),
            tau_sq=float(p.get("msprt_tau_sq", 0.015)),
            srm_alpha=float(p.get("srm_alpha", 0.001)),
            min_srm_viewers_total=int(p.get("min_srm_viewers_total", p.get("min_srm_exposures", 20))),
            min_srm_record_rows=int(p.get("min_srm_record_rows", p.get("min_srm_exposures", 20))),
            min_viewers_per_arm=int(p.get("min_viewers_per_arm", p.get("min_sequential_samples_per_arm", 10))),
            control_variant=str(p.get("fallback_variant", "control")),
            max_bounce_lift=float(p.get("max_bounce_lift", 0.05)),
            completion_threshold=float(p.get("completion_ratio_threshold", 0.75)),
            max_episodes_per_viewer=int(p.get("binge_episode_cap", 8)),
            heavy_viewer_episodes=int(p.get("heavy_viewer_episodes", 20)),
            depth_shift_ratio=float(p.get("depth_shift_ratio", 1.25)),
            chain_gap_seconds=None if gap is None else int(gap),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "alpha": self.alpha,
            "tau_sq": self.tau_sq,
            "srm_alpha": self.srm_alpha,
            "min_srm_viewers_total": self.min_srm_viewers_total,
            "min_srm_record_rows": self.min_srm_record_rows,
            "min_viewers_per_arm": self.min_viewers_per_arm,
            "control_variant": self.control_variant,
            "max_bounce_lift": self.max_bounce_lift,
            "completion_threshold": self.completion_threshold,
            "max_episodes_per_viewer": self.max_episodes_per_viewer,
            "heavy_viewer_episodes": self.heavy_viewer_episodes,
            "depth_shift_ratio": self.depth_shift_ratio,
            "chain_gap_seconds": self.chain_gap_seconds,
        }


@dataclass(frozen=True)
class BingeChain:
    """同一观众、同一剧目内按连续集号切出的一条连刷链。"""

    chain_id: str
    viewer_id: str
    variant: str
    drama_id: str
    start_episode: int
    end_episode: int
    episode_span: int
    distinct_episodes: int
    event_count: int
    start_ts: int
    end_ts: int
    event_ids: tuple[str, ...] = field(default_factory=tuple)

    def to_dict(self) -> dict[str, Any]:
        return {
            "chain_id": self.chain_id,
            "viewer_id": self.viewer_id,
            "variant": self.variant,
            "drama_id": self.drama_id,
            "start_episode": self.start_episode,
            "end_episode": self.end_episode,
            "episode_span": self.episode_span,
            "distinct_episodes": self.distinct_episodes,
            "event_count": self.event_count,
            "start_ts": self.start_ts,
            "end_ts": self.end_ts,
            "event_ids": list(self.event_ids),
        }


@dataclass(frozen=True)
class ViewerCluster:
    """随机化单位（观众簇）的去偏聚合画像。"""

    viewer_id: str
    variant: str
    episode_count: int
    chain_count: int
    max_chain_events: int
    max_chain_span: int
    completion_mean: float
    cuped_score: float
    bounce_count: int
    bounce_rate: float
    paid_cents: int
    paid: bool
    weight: int
    is_heavy: bool
    baseline_covariate: float
    event_ids: tuple[str, ...] = field(default_factory=tuple)

    def to_dict(self) -> dict[str, Any]:
        return {
            "viewer_id": self.viewer_id,
            "variant": self.variant,
            "episode_count": self.episode_count,
            "chain_count": self.chain_count,
            "max_chain_events": self.max_chain_events,
            "max_chain_span": self.max_chain_span,
            "completion_mean": round(self.completion_mean, 8),
            "cuped_score": round(self.cuped_score, 8),
            "bounce_count": self.bounce_count,
            "bounce_rate": round(self.bounce_rate, 6),
            "paid_cents": self.paid_cents,
            "paid": self.paid,
            "weight": self.weight,
            "is_heavy": self.is_heavy,
            "baseline_covariate": round(self.baseline_covariate, 8),
            "event_ids": list(self.event_ids),
        }


@dataclass(frozen=True)
class BingeArmProfile:
    """单个实验臂的观众簇、连刷深度与封顶加权统计。"""

    variant: str
    viewer_count: int
    episode_count: int
    chain_count: int
    total_weight: int
    effective_sample_size: float
    heavy_viewer_count: int
    max_viewer_episodes: int
    top_viewer_episode_share: float
    top_viewer_weight_share: float
    episodes_per_viewer: float
    median_episodes_per_viewer: float
    episode_bounce_rate: float
    capped_bounce_rate: float
    raw_completion_weighted: float
    cuped_completion_weighted: float
    cluster_score_mean: float
    cluster_score_variance: float
    cluster_variance_of_mean: float
    paid_viewers: int
    paid_cents: int
    chains: list[BingeChain] = field(default_factory=list)
    viewers: list[ViewerCluster] = field(default_factory=list)

    def to_dict(self, *, include_members: bool = True) -> dict[str, Any]:
        data = {
            "variant": self.variant,
            "sampling_unit": "viewer_cluster",
            "viewer_count": self.viewer_count,
            "episode_count": self.episode_count,
            "chain_count": self.chain_count,
            "capped_total_weight": self.total_weight,
            "effective_sample_size_kish": round(self.effective_sample_size, 6),
            "heavy_viewer_count": self.heavy_viewer_count,
            "max_viewer_episodes": self.max_viewer_episodes,
            "top_viewer_episode_share": round(self.top_viewer_episode_share, 6),
            "top_viewer_weight_share": round(self.top_viewer_weight_share, 6),
            "episodes_per_viewer": round(self.episodes_per_viewer, 6),
            "median_episodes_per_viewer": round(self.median_episodes_per_viewer, 6),
            "episode_bounce_rate": round(self.episode_bounce_rate, 6),
            "capped_bounce_rate": round(self.capped_bounce_rate, 6),
            "raw_completion_weighted": round(self.raw_completion_weighted, 8),
            "cuped_completion_weighted": round(self.cuped_completion_weighted, 8),
            "cluster_score_mean": round(self.cluster_score_mean, 8),
            "cluster_score_variance": round(self.cluster_score_variance, 10),
            "cluster_variance_of_mean": round(self.cluster_variance_of_mean, 10),
            "paid_viewers": self.paid_viewers,
            "paid_cents": self.paid_cents,
            "chains": [c.to_dict() for c in self.chains],
        }
        if include_members:
            data["viewers"] = [v.to_dict() for v in self.viewers]
        return data


@dataclass(frozen=True)
class DepthArmStat:
    """单臂活动深度（集数/观众）诊断。"""

    variant: str
    viewer_count: int
    episode_count: int
    episodes_per_viewer: float
    capped_weight: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "variant": self.variant,
            "viewer_count": self.viewer_count,
            "episode_count": self.episode_count,
            "episodes_per_viewer": round(self.episodes_per_viewer, 6),
            "capped_weight": self.capped_weight,
        }


@dataclass(frozen=True)
class ActivityDepthShift:
    """行级记录失衡是否仅由追剧深度提升造成（流量本身均衡）。"""

    shift_detected: bool
    depth_ratio: float
    ratio_threshold: float
    traffic_record_chi2_gap: float
    arms: list[DepthArmStat] = field(default_factory=list)
    explanation: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "shift_detected": self.shift_detected,
            "depth_ratio_treatment_vs_control": round(self.depth_ratio, 6),
            "ratio_threshold": self.ratio_threshold,
            "traffic_record_chi2_gap": round(self.traffic_record_chi2_gap, 6),
            "arms": [a.to_dict() for a in self.arms],
            "explanation": self.explanation,
        }


@dataclass(frozen=True)
class BingeAwareProbeResult:
    """观众单位权威 SRM + 集行单位诊断 SRM + 活动深度迁移归类。"""

    experiment_id: str
    status_code: str
    srm_alert: bool
    sampling_unit: str
    traffic_srm: "SRMProbeResult"  # 观众去重计数，权威
    record_srm: "SRMProbeResult"  # 播剧记录行计数，仅诊断
    activity_shift: ActivityDepthShift
    diagnostics: list[str] = field(default_factory=list)

    @property
    def chi_square(self) -> float:
        return float(self.traffic_srm.chi_square)

    @property
    def p_value(self) -> float:
        return float(self.traffic_srm.p_value)

    def to_dict(self) -> dict[str, Any]:
        return {
            "experiment_id": self.experiment_id,
            "status_code": self.status_code,
            "srm_alert": self.srm_alert,
            "sampling_unit": self.sampling_unit,
            "chi_square": round(self.chi_square, 6),
            "p_value": round(self.p_value, 8),
            "traffic_srm": self.traffic_srm.to_dict(),
            "record_srm": self.record_srm.to_dict(),
            "activity_depth_shift": self.activity_shift.to_dict(),
            "diagnostics": list(self.diagnostics),
        }


@dataclass(frozen=True)
class BingeGateReport:
    """连刷去偏全链路报告：链清单、臂画像、双轨探针、簇序贯置信带与确定性指纹。"""

    experiment_id: str
    launch_ts: int
    eval_end_ts: int
    treatment_variant: str
    control_variant: str
    config: BingeGuardConfig
    chains: list[BingeChain]
    arms: dict[str, BingeArmProfile]
    probe: BingeAwareProbeResult
    verdict: SequentialVerdict
    input_digest: str
    fingerprint: str
    business_key: dict[str, Any]
    naive_verdict: SequentialVerdict | None = None
    cross_variant_viewers: list[str] = field(default_factory=list)
    diagnostics: list[str] = field(default_factory=list)

    def audit_summary(self) -> dict[str, Any]:
        """嵌入发布单 audit_trail 的紧凑业务摘要（参与回执哈希）。"""
        return {
            "engine": "binge_guard",
            "sampling_unit": "viewer_cluster_capped",
            "fingerprint": self.fingerprint,
            "input_digest": self.input_digest,
            "probe_status": self.probe.status_code,
            "probe_srm_alert": self.probe.srm_alert,
            "traffic_chi_square": round(self.probe.chi_square, 6),
            "traffic_p_value": round(self.probe.p_value, 8),
            "record_chi_square": round(self.probe.record_srm.chi_square, 6),
            "record_p_value": round(self.probe.record_srm.p_value, 8),
            "activity_depth_shift": self.probe.activity_shift.shift_detected,
            "depth_ratio": round(self.probe.activity_shift.depth_ratio, 6),
            "verdict": self.verdict.verdict,
            "cuped_effect": round(self.verdict.cuped_effect, 6),
            "always_valid_p": round(self.verdict.always_valid_p, 8),
            "ci_low": round(self.verdict.ci_low, 6),
            "ci_high": round(self.verdict.ci_high, 6),
            "bounce_lift": round(self.verdict.bounce_lift, 6),
            "arm_viewers": {v: p.viewer_count for v, p in sorted(self.arms.items())},
            "arm_episode_rows": {v: p.episode_count for v, p in sorted(self.arms.items())},
            "arm_capped_weight": {v: p.total_weight for v, p in sorted(self.arms.items())},
            "arm_effective_n": {v: round(p.effective_sample_size, 3) for v, p in sorted(self.arms.items())},
            "chain_count": len(self.chains),
            "cross_variant_viewers": list(self.cross_variant_viewers),
        }

    def to_dict(self) -> dict[str, Any]:
        return {
            "experiment_id": self.experiment_id,
            "launch_ts": self.launch_ts,
            "eval_end_ts": self.eval_end_ts,
            "treatment_variant": self.treatment_variant,
            "control_variant": self.control_variant,
            "config": self.config.to_dict(),
            "chains": [c.to_dict() for c in self.chains],
            "arms": {v: p.to_dict() for v, p in sorted(self.arms.items())},
            "probe": self.probe.to_dict(),
            "sequential": self.verdict.to_dict(),
            "naive_row_level_sequential": self.naive_verdict.to_dict() if self.naive_verdict else None,
            "input_digest": self.input_digest,
            "fingerprint": self.fingerprint,
            "business_key": dict(self.business_key),
            "cross_variant_viewers": list(self.cross_variant_viewers),
            "diagnostics": list(self.diagnostics),
        }
