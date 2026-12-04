# 工程深度与陷阱登记

- 项目名称：短剧剧场推荐实验分层路由与负向指标熔断引擎 (`shortplay_ab_gate`)
- 领域：AI/ML - 搜索与推荐
- 规模：精简
- 形态：纯后端（CLI + JSON HTTP API，Python 3.11 零第三方依赖）
- 持久化：SQLite WAL (`src/shortplay_ab_gate/core/gate_store.py`)

## 功能模块

| 编号 | 模块 | 职责说明 | 核心文件 | 独立测试 |
| --- | --- | --- | --- | --- |
| M1 | `domain_partition` | 互斥域分层继承图构建、环检测与乐观锁版本发布 | `src/shortplay_ab_gate/domain_partition/contracts.py`, `src/shortplay_ab_gate/domain_partition/graph_engine.py`, `src/shortplay_ab_gate/domain_partition/service.py` | `tests/test_domain_partition.py` |
| M2 | `audience_filter` | 观众档位/客群定向、`[start, end)` 时间窗匹配与同域重叠冲突标记 | `src/shortplay_ab_gate/audience_filter/contracts.py`, `src/shortplay_ab_gate/audience_filter/window_matcher.py`, `src/shortplay_ab_gate/audience_filter/service.py` | `tests/test_audience_filter.py` |
| M3 | `salt_router` | 绑定域盐与实验盐的确定性哈希分流、批处理一致性与陈旧缓存失效重算 | `src/shortplay_ab_gate/salt_router/contracts.py`, `src/shortplay_ab_gate/salt_router/hash_allocator.py`, `src/shortplay_ab_gate/salt_router/service.py` | `tests/test_salt_router.py` |
| M4 | `imbalance_probe` | 样本比例失配（SRM）皮尔逊卡方检验与空曝光/全零付费安全分片诊断 | `src/shortplay_ab_gate/imbalance_probe/contracts.py`, `src/shortplay_ab_gate/imbalance_probe/srm_detector.py`, `src/shortplay_ab_gate/imbalance_probe/service.py` | `tests/test_imbalance_probe.py` |
| M5 | `sequential_eval` | PIT 历史完播协变量（CUPED）、Welford 在线稳健方差与 mSPRT 序贯评估 | `src/shortplay_ab_gate/sequential_eval/contracts.py`, `src/shortplay_ab_gate/sequential_eval/msprt_estimator.py`, `src/shortplay_ab_gate/sequential_eval/service.py` | `tests/test_sequential_eval.py` |
| M6 | `killswitch_engine` | 负向跳出率/完播退化/SRM 告警自动止损熔断、乐观锁更新与缓存清退 | `src/shortplay_ab_gate/killswitch_engine/contracts.py`, `src/shortplay_ab_gate/killswitch_engine/breaker_policy.py`, `src/shortplay_ab_gate/killswitch_engine/service.py` | `tests/test_killswitch_engine.py` |
| M7 | `rollout_docket` | 放量审批与止损熔断案卷签发、SHA-256 回执核验与跨模块版本传播审计 | `src/shortplay_ab_gate/rollout_docket/contracts.py`, `src/shortplay_ab_gate/rollout_docket/docket_ledger.py`, `src/shortplay_ab_gate/rollout_docket/service.py` | `tests/test_rollout_docket.py` |

## 陷阱登记

| 编号 | 风险描述 | 工程处理策略 | 处理位置 | 测试 |
| --- | --- | --- | --- | --- |
| TRAP-20 | 实验互斥域父子嵌套继承出现循环引用，导致拓扑解析死循环 | 三色 DFS 检测父子链环路并返回完整环路径，拒绝发布或重挂父节点 | `src/shortplay_ab_gate/domain_partition/graph_engine.py` | `tests/test_domain_partition.py::TestDomainPartition::test_trap20_detects_cyclic_domain_inheritance_with_path` |
| TRAP-23 | 排期边界时间点归属歧义导致相邻实验重复命中或漏判 | 严格采用半开区间 `[start_ts, end_ts)` 判定，保证相邻排期 `[t0, t1)` 与 `[t1, t2)` 连续衔接且不重叠 | `src/shortplay_ab_gate/audience_filter/window_matcher.py` | `tests/test_audience_filter.py::TestAudienceFilter::test_trap23_half_open_window_boundaries_and_adjacent_schedules` |
| TRAP-25 | 同互斥域下多个实验排期生效时间重叠导致串桶污染 | 对同域排期做两两区间相交审计，持久化 `CONFLICT_BLOCKED` 标记并阻断参与分流 | `src/shortplay_ab_gate/audience_filter/window_matcher.py` | `tests/test_audience_filter.py::TestAudienceFilter::test_trap25_overlapping_same_domain_schedules_flagged_and_blocked` |
| TRAP-26 | 域盐值配置或熔断开关并发修改时陈旧提交覆盖最新状态 | 在 SQLite 更新语句中强制校验 `expected_version == lock_version`，版本不匹配抛出 `OptimisticLockConflict` | `src/shortplay_ab_gate/domain_partition/service.py`, `src/shortplay_ab_gate/killswitch_engine/service.py` | `tests/test_domain_partition.py::TestDomainPartition::test_trap26_optimistic_lock_rejects_stale_salt_update`, `tests/test_killswitch_engine.py::TestKillswitchEngine::test_trap26_optimistic_lock_rejects_stale_killswitch_trip_and_reset` |
| TRAP-32 | 序贯检验在大偏移量或常数零方差序列下发生灾难性抵消、除零或 NaN | 采用 Welford 单趟在线归约计算均值/方差与协方差，对零方差协变量返回 `theta=0.0` 并对零方差检验安全护栏 | `src/shortplay_ab_gate/sequential_eval/msprt_estimator.py` | `tests/test_sequential_eval.py::TestSequentialEval::test_trap32_welford_large_offset_anti_naive_stability`, `tests/test_sequential_eval.py::TestSequentialEval::test_trap32_constant_zero_variance_sequence_no_nan_or_div_zero` |
| TRAP-42 | 实验后观看日志混入 CUPED 基线特征导致未来信息穿越 | 严格按 `event_ts < launch_ts` 截断提取历史基线完播率，实验后记录增改绝不改变基线协变量 | `src/shortplay_ab_gate/sequential_eval/msprt_estimator.py` | `tests/test_sequential_eval.py::TestSequentialEval::test_trap42_pit_baseline_invariant_under_post_launch_mutations` |
| TRAP-43 | 全零付费或空曝光实验分片在转化率、ARPPU 与卡方计算时出现 0/0 崩溃 | 统一使用 `safe_ratio` 防除零，并返回显式状态码 `EMPTY_EXPOSURE_SLICE` 与 `ZERO_PAY_SLICE` | `src/shortplay_ab_gate/imbalance_probe/srm_detector.py` | `tests/test_imbalance_probe.py::TestImbalanceProbe::test_trap43_empty_exposure_slice_returns_explicit_code_without_zero_division`, `tests/test_imbalance_probe.py::TestImbalanceProbe::test_trap43_zero_pay_slice_safe_arppu_and_status` |
| TRAP-53 | 批量会话路由受批次大小或顺序影响导致与单条路由结果不一致 | `allocate_batch` 逐项调用无状态纯函数 `allocate_single`，单条、正序批量与逆序批量逐项比特一致 | `src/shortplay_ab_gate/salt_router/hash_allocator.py` | `tests/test_salt_router.py::TestSaltRouter::test_trap53_batch_invariance_single_vs_batch_and_reversed_order` |
| TRAP-54 | 实验域配置、分桶盐值或熔断开关变更后继续命中陈旧路由缓存 | 路由缓存强制比对 `domain_digest`、`salt_digest` 与 `killswitch_version`，任一不一致即判 `STALE_RECOMPUTED` 并重算写回 | `src/shortplay_ab_gate/salt_router/service.py` | `tests/test_salt_router.py::TestSaltRouter::test_trap54_stale_cache_rejected_after_domain_salt_rotation`, `tests/test_salt_router.py::TestSaltRouter::test_trap54_stale_cache_rejected_when_killswitch_version_bumps` |
