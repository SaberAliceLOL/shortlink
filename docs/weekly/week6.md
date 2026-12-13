## Week 6 (2026-12-13)

- **计划完成**：Celery + Redis 异步统计、批量聚合落库、302 vs 301、
  真实 IP 解析、过期清理、压测对比同步写 vs 异步批写
- **实际完成**：全部完成。核心产出是"内存聚合 + 批量 upsert"，
  实测比同步写快 560 倍（纯计数口径）；完整服务在统计全开下 1111 QPS，
  与 Week 5 关闭埋点同区间
- **卡住的地方**：两个（SQL 方言坑、方言选择的实现方式），详见下
- **下周调整**：Week 7 要补 `url_map.expires_at` 字段才能做"短链过期"，
  Week 6 只做了统计孤儿行清理。不预留想象中的需求是对的——
  没有 expires_at 就写过期逻辑等于写了个用不上的分支
- **学到的关键认知（一句话）**：
  **"异步"不等于"快"，减少 IO 次数才是。** 每请求投递一个消息只是把瓶颈
  从 MySQL 挪到 Redis；真正的解法是先把 N 次写聚合成 1 次。
  另一个认知：**统计是旁路信息，它的失败不应该影响主流程**——
  落库失败回缓冲重试、进程被杀丢几秒，这些代价必须主动讲清楚。

## 本周产出清单

| 产出 | 位置 |
|---|---|
| 访问计数聚合器（进程内 dict + 批量 upsert） | `app/services/hit_counter.py` |
| 进程内 flush 调度器（含优雅关闭收尾） | `app/services/stats_scheduler.py` |
| Celery 应用与两个任务（flush / 清理） | `app/tasks.py` |
| 真实 IP 解析（XFF 从右往左扫） | `app/services/client_ip.py` |
| 统计聚合表 + 迁移 | `app/models/url_stat.py`、`alembic/versions/a1f7c3d92e10_*` |
| 统计查询接口 | `GET /api/stats/{code}` |
| 三种统计形态对照压测 | `scripts/bench_stats.py` |
| 技术笔记（含全部实测数据） | `docs/stats.md` |
| 生产编排加 worker + beat | `docker-compose.prod.yml` |
| 测试：117 → 140 个 | `tests/test_stats.py` |

## 两个真实故障（面试素材）

### 1. `INTERVAL :days DAY` 根本绑不了参数

清理任务最初写成：

```sql
DELETE FROM url_stat WHERE last_hit_at < NOW() - INTERVAL :days DAY
```

`:days` 在 `INTERVAL` 后面是**标识符位置**，不是值位置——MySQL 不接受绑定，
SQLite 更是连 INTERVAL 类型都没有。修法：Python 侧算好 `cutoff` 再传。

**教训**：SQL 里"看起来像参数"的位置不一定能绑参数。测试跑 SQLite 时
更容易掩盖这类方言差异。

### 2. sessionmaker 被当成 session 用了

`BatchWriter` 最初的设计是收一个 `engine_factory`，flush 里
`async with factory() as session`。但调用方传的是 `lambda: AsyncSessionLocal`——
`factory()` 返回的是 sessionmaker 而不是 session，`async with` 直接炸。
测试里三个用例同时失败才暴露。

修法：构造参数直接收 `async_sessionmaker`（它本身是"调用即得 session"的对象），
语义统一。**教训**：工厂套工厂的类型签名必须靠 mypy 守住，
`# type: ignore` 掩盖过一次，第二次就是运行时炸。

## 实测数据摘要

三种统计形态（100 并发 / 4000 次访问 / 50 个热点码）：

| 统计形态 | QPS | P50 | P99 |
|---|---|---|---|
| A. 同步写（每请求 UPDATE） | 1250 | 70.8ms | 335ms |
| B. Redis RPUSH（每请求往返） | 4345 | 11.1ms | 322ms |
| C. 内存聚合 + 批量写 | **705105** | ~0ms | ~0ms |

端到端（Locust，统计全开，100 并发）：

| 指标 | 数值 |
|---|---|
| QPS | 1111 |
| P50 | 41ms |
| 失败 | 0 |
| 落库验证 | 35738 请求 → 43785 次访问 / 645 行 |

C 的 70 万是纯计数上界；端到端 1111 QPS 与 Week 5 关闭埋点的 1200-1450
同区间——**统计不再是瓶颈**，这是本周的核心结论。

## 面试素材（本周新增四个故事）

1. **"统计怎么不拖慢跳转"** —— 三级对比 1250 → 4345 → 70 万。
   核心不是"用队列"，而是减少 IO 次数。
2. **"XFF 取哪个 IP"** —— 从右往左扫、跳过内网段；取第一个是教科书级错误。
   能说清方法成立的前提（Nginx 反代后面）。
3. **"302 还是 301"** —— 301 被浏览器永久缓存，统计从第二次访问起全丢。
4. **"异步统计会丢数据吗"** —— 三个边界主动讲清：落库失败回缓冲、
   kill -9 丢几秒、优雅关闭靠 lifespan 顺序兜底。

## 下周预告（Week 7：可观测性与上线）

- Prometheus 指标暴露 + Grafana 看板（QPS / 延迟分位 / 命中率 / 队列积压）
- 结构化日志（JSON + request_id 全链路）
- 告警规则（队列积压、错误率阈值）
- Nginx 配置补全（负载均衡 / access log）
- 生产部署更新（systemd / compose 加监控栈）
