# 接口与存储契约规范 (`shortplay_ab_gate`)

## 1. 模块依赖拓扑（有向无环图）

跨模块依赖严格通过各子包公开的 `contracts.py`、`service.py` 或 `__init__.py` 门面衔接，禁止跨模块直接导入内部算法文件：

```text
core.gate_store (SQLite WAL)
  <- domain_partition (M1)
  <- audience_filter (M2)
  <- salt_router (M3) -> audience_filter, domain_partition
  <- imbalance_probe (M4) -> salt_router
  <- sequential_eval (M5)
  <- killswitch_engine (M6) -> domain_partition, imbalance_probe, sequential_eval
  <- rollout_docket (M7) -> M1..M6
```

## 2. SQLite WAL 持久化表结构

数据库启用 `PRAGMA journal_mode=WAL; PRAGMA synchronous=NORMAL; PRAGMA foreign_keys=ON;`：

1. `domain_nodes`：互斥域树节点（`domain_id`, `parent_domain_id`, `layer_name`, `traffic_slots`, `salt`, `config_digest`, `lock_version`, `status`, `updated_at`, `metadata_json`）。
2. `experiment_schedules`：实验排期与受众规则（`experiment_id`, `domain_id`, `treatment_weights_json`, `target_tiers_json`, `target_cohorts_json`, `start_ts`, `end_ts`, `salt`, `lock_version`, `status`, `conflict_flag`, `conflict_reason`）。
3. `killswitch_states`：域级熔断开关状态（`domain_id`, `tripped`, `blocked_variants_json`, `reason_code`, `trigger_metric`, `observed_value`, `threshold_value`, `lock_version`, `tripped_at`, `operator`）。
4. `routing_cache`：会话级路由缓存（`cache_key`, `session_id`, `domain_id`, `domain_digest`, `salt_digest`, `killswitch_version`, `assigned_experiment_id`, `assigned_variant`, `bucket_slot`, `cached_at`, `payload_json`）。
5. `watch_events`：带时间戳的实验前与实验期短剧观看及跳出日志（`event_id`, `viewer_id`, `experiment_id`, `variant`, `drama_id`, `episode_no`, `event_ts`, `watch_seconds`, `duration_seconds`, `bounced`, `paid_cents`）。
6. `rollout_dockets`：放量审批与止损熔断案卷（`docket_id`, `domain_id`, `experiment_id`, `decision`, `domain_version`, `killswitch_version`, `srm_status`, `eval_verdict`, `audit_trail_json`, `receipt_hash`, `created_at`）。
7. `version_propagation_log`：跨模块版本变更与缓存清退审计流水（`seq`, `source_module`, `target_module`, `domain_id`, `from_version`, `to_version`, `event_kind`, `detail_json`, `recorded_at`）。

## 3. 核心状态码与决策枚举

### 3.1 SRM 与分片健康状态码 (`imbalance_probe`)
- `HEALTHY`：样本分流比例符合预期权重且存在正常付费转化。
- `ZERO_PAY_SLICE`：样本分流正常，但所有曝光分片 `paid_users == 0`，付费指标安全归零。
- `EMPTY_EXPOSURE_SLICE`：总曝光为 0，跳过卡方除零计算。
- `PARTIAL_EMPTY_SLICE`：部分实验组曝光为 0。
- `INSUFFICIENT_EXPOSURES`：总曝光低于最小 SRM 检验阈值。
- `SRM_ALERT`：卡方检验 `p_value < srm_alpha`，触发严重分流失配告警。

### 3.2 序贯评估结论 (`sequential_eval`)
- `DEGRADED_STOP`：Always-Valid mSPRT 显著退化或跳出率显著恶化，建议立即止损。
- `POSITIVE_SHIP`：Always-Valid mSPRT 显著正向提升且无跳出率恶化。
- `INCONCLUSIVE_CONTINUE`：尚未越过序贯决策边界，继续观察。
- `INSUFFICIENT_DATA`：任一实验组样本量不足最低下限。

### 3.3 放量案卷决策 (`rollout_docket`)
- `APPROVE_RAMP`：护栏通过且正向提升显著，批准放量。
- `STOP_LOSS_TRIPPED`：触发负向指标或 SRM 熔断，阻断实验组流量并签发止损单。
- `BLOCKED_SCHEDULE_CONFLICT`：同域存在排期重叠冲突，禁止放量。
- `HOLD_LOW_TRAFFIC` / `HOLD_MONITOR`：样本不足或结论未定，保持观察。

## 4. 跨模块版本传播链

1. `domain_partition` 修改域盐值或父子结构 -> 乐观锁版本递增 -> 清退 `routing_cache` 并写入 `DOMAIN_SALT_UPDATED` / `DOMAIN_CONFIG_ROTATED`。
2. `killswitch_engine` 触发或重置止损开关 -> 乐观锁版本递增 -> 清退 `routing_cache` 并写入 `KILLSWITCH_TRIPPED` / `GUARDRAIL_KILLSWITCH_TRIPPED`。
3. `salt_router` 读取缓存时核验 `(domain_digest, salt_digest, killswitch_version)` -> 若不一致标记 `STALE_RECOMPUTED` 并按最新状态重算，命中熔断组时强制回退至 `control`。
4. `rollout_docket` 汇总 M1..M6 状态、执行放量后路由抽检，签发带 SHA-256 摘要回执的案卷供复核验签。
