> 本地环境准备见 [RUNNING.md](RUNNING.md)。当前执行环境不提供 Docker，不要先尝试 `docker compose`。

# 短剧剧场推荐实验分层路由与负向指标熔断引擎 (`shortplay_ab_gate`)

面向短剧剧场推荐场景的纯 Python 3.11 标准库 A/B 实验分层路由与自动止损熔断引擎。核心业务流将「短剧剧场实验分流会话」通过互斥域拓扑校验、半开时间窗受众定向、带盐确定性哈希分桶、样本比例失配（SRM）探测与 Point-in-Time 序贯显著性检验，输出「互斥域名路由结果与负向退化止损单」，全链路状态以 SQLite WAL 持久化并在模块间传播版本。

## 模块架构

- `domain_partition`：互斥域与分层继承依赖图构建、三色 DFS 环检测、流量槽位守恒校验与乐观锁版本发布。
- `audience_filter`：观众会员档位与新老客群定向、半开区间 `[start, end)` 时间窗校验与同域排期重叠冲突标记。
- `salt_router`：绑定域盐与实验盐的 SHA-256 确定性分桶路由、单条/批量逐项一致保障，以及配置/熔断版本变更后的陈旧缓存自动失效重算。
- `imbalance_probe`：剧场分流样本比例失配（SRM）皮尔逊卡方检验，及全零付费/空曝光分片安全计算（防 0/0 与 NaN）。
- `sequential_eval`：严格按实验启动时刻回溯的 Point-in-Time（PIT）历史完播协变量（CUPED）、Welford 单趟在线稳健方差与 mSPRT Always-Valid 序贯护栏检验。
- `killswitch_engine`：当剧集跳出率飙升、完播序贯退化或 SRM 告警触发时自动执行止损熔断，以乐观锁持久化熔断状态至 SQLite 并立即清退下游路由缓存。
- `rollout_docket`：串联全链路生成带 SHA-256 篡改校验回执的放量审批单或止损熔断案卷，审计跨模块版本传播记录。

## 快速运行（零第三方依赖）

本项目仅依赖 Python 3.11 标准库，无需安装任何第三方包。

```bash
# 1. 运行全量单元测试与端到端集成测试
PYTHONPATH=src python3 -m unittest discover -s tests -p "test_*.py" -v

# 2. 运行标准放量 + 负向跳出率熔断端到端演示
PYTHONPATH=src python3 -m shortplay_ab_gate.cli demo

# 3. 运行脏数据与边界压测（循环域、重叠排期、全零付费、未来记录防穿越、陈旧缓存）
PYTHONPATH=src python3 -m shortplay_ab_gate.cli degraded

# 4. 启动本地 JSON HTTP 服务（容器内监听 8000，Compose 映射至宿主机 18217）
PYTHONPATH=src python3 -m shortplay_ab_gate.server --host 0.0.0.0 --port 8000
```

## CLI 子命令

| 子命令 | 说明 |
| --- | --- |
| `demo` | 加载 `sample_data/` 运行健康放量与冷启跳出率飙升自动止损全流程 |
| `degraded` | 运行循环依赖、重叠排期、空曝光/全零付费、PIT 防穿越、乐观锁冲突与盐值轮换压测 |
| `route` | 按 `--domain`、`--viewer`、`--tier`、`--cohort`、`--ts` 执行单会话路由 |
| `evaluate` | 对指定 `--experiment` 执行 SRM 探测与 PIT mSPRT 序贯评估 |
| `killswitch` | 查询（`status`）、手动熔断（`trip`）或重置（`reset`）指定域止损开关 |
| `docket` | 签发或查询实验放量/止损案卷与回执校验结果 |

## HTTP API 端点

- `GET /healthz`：服务与 SQLite WAL 状态检查
- `GET /routes`：返回全部可用 JSON API 路由清单
- `POST /api/domains/publish`：校验并发布互斥域拓扑
- `POST /api/schedules/register`：注册实验排期并执行同域重叠审计
- `POST /api/route`：执行单会话或批量会话确定性分流
- `POST /api/probe/srm`：执行 SRM 卡方检验与零付费安全分片诊断
- `POST /api/eval/sequential`：执行 PIT CUPED + Welford mSPRT 序贯检验
- `POST /api/killswitch/evaluate`：查询、触发或重置熔断开关（带乐观锁校验）
- `GET /api/dockets` / `POST /api/dockets/issue`：查询或签发实验放量/止损案卷

## 容器启动

```bash
docker compose up --build
curl http://127.0.0.1:18217/healthz
```
