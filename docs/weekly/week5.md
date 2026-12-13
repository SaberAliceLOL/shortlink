## Week 5 (2026-12-13)

- **计划完成**：学 Locust、建立正式基线、逐项优化（本地 LRU → uvloop → 连接池 → 异步日志）、
  py-spy 火焰图、多级缓存的必要性用数据回答
- **实际完成**：全部完成。本地 LRU（L1）、Locust 压测脚本、种子数据脚本、
  py-spy 火焰图、完整四档对照数据；uvloop 复测结论为"无收益"（如实记录）
- **卡住的地方**：四个，全是压测打出来的（详见下）
- **下周调整**：连接池那一环比原计划更重要——原本排在"异步化写日志"之后，
  实测证明它是 Week 5 最大的单步收益。Week 6 的 Celery 批量落库会继续
  放大"突发流量"这个形态，池大小需要在 Week 6 再复核一次
- **学到的关键认知（一句话）**：
  **优化会移动瓶颈。** 加 L1 让回源从"稳定 4%"变成"突发冷启动 100 并发"，
  于是连接池从"够用"变成"打穿"。只盯单个优化项看不出因果链，
  必须按"改一个 → 压测 → 看下一个瓶颈"的顺序走。
  第二个认知：**压测工具的行为不等于你以为的行为。** Locust 默认跟随 302，
  第一轮 100% 请求打到外网 example.com——这是同类问题的第三次出现
  （Week 3 是 httpx 自身瓶颈）。

## 本周产出清单

| 产出 | 位置 |
|---|---|
| 进程内 L1 LRU（TTL + 惰性过期 + 分层统计） | `app/services/local_lru.py` |
| 多级缓存接入（L1 → L2 → DB，只缓存正结果） | `app/services/cache.py` |
| 跳转路径惰性 session（py-spy 产出） | `app/api/shortlink.py` + `app/services/shortlink_service.py` |
| Locust 压测脚本（Zipf 热点、多场景、禁跟随重定向） | `scripts/locustfile.py` |
| 压测数据准备脚本 | `scripts/seed_bench.py` |
| 火焰图（speedscope + SVG） | `docs/cached_speedscope.json`、`docs/cached_v2.svg` |
| 压测与优化技术笔记（含全部实测数据） | `docs/bench.md` |
| 测试：91 → 117 个 | `tests/` |

## 四个真实故障（面试素材）

### 1. Locust 默认跟随 302，第一轮 100% 打到外网

第一轮：**100% 请求 404、P50 300ms**。排查：curl 直打正常 302 →
httpx follow 后 example.com 返回 404 → Locust 基于 requests，`allow_redirects`
默认 True。修法：跳转接口压测 `allow_redirects=False`。
**教训**：被测对象是"返回 302"这个动作；跟随重定向把外网 RTT 全算进延迟。

### 2. 惰性 session 炸出连接池耗尽

py-spy 显示 `Session.__init__ + IdentityMap.__init__` 占热路径 ~7%，
但 >96% 请求被 L1/L2 挡住根本用不到 session。改成惰性后压测：
**220/14858 失败**，日志 `QueuePool limit of size 10 overflow 20 reached`。
100 并发冷启动 miss 瞬间要 100 个并发回源，池 30 直接打穿。
修法：池 10+20 → 20+40（MySQL max_connections=151，单 worker 占 40%）。

### 3. 环境变量没生效

nohup 链式启动时 `DB_POOL_SIZE=20` 写了但服务没吃到，
靠 `/proc/<pid>/environ` 才发现。**启动参数必须验证生效**，
配置漂移的压测数字一文不值。

### 4. WSL 噪声 15%

同一场景两轮差 15%（1449 vs 1240）。结论取多轮中位数，
2 倍以上差异才是信号。这是"数字要能复现"的具体执行标准。

## 实测数据摘要

Locust 端到端（100 并发 / Zipf 热点 / 30s）：

| 优化步骤 | QPS | P50 | P99 | 失败 |
|---|---|---|---|---|
| 基线（无缓存） | 501 | 80ms | 770ms | 0 |
| + Redis Cache Aside | 998 | 56ms | 140ms | 0 |
| + 本地 L1 LRU | 1104 | 39ms | 140ms | 0 |
| + 惰性 session（池 10+20） | 455 | — | — | 220 |
| + 连接池 20+40 | **1449** | **26ms** | **88ms** | 0 |

L1 命中率 96.9%；uvloop 复测：1269 QPS / P99 100ms（无收益，噪声内）。

## 面试素材（本周新增四个故事）

1. **"多级缓存的必要性"** —— 正常路径 P50 56→39ms；故障路径 L1 让热点在
   Redis 挂掉时照常服务。"降级不掉速"是核心价值，延迟收益是附带的。
2. **"压测 100% 失败怎么排查"** —— Locust 默认跟随 302 全流量打外网。
   排查链：curl → httpx 分辨 follow → 定位 allow_redirects。
3. **"讲一个 py-spy 定位的问题"** —— Session 构造占 7% 但 96% 用不到；
   改惰性后炸出连接池耗尽。优化会移动瓶颈。
4. **"uvloop 值不值得开"** —— 三轮测量结论稳定：分指标。本周无收益就明说。

## 下周预告（Week 6：异步任务与统计）

- Celery + Redis：访问日志投递进队列
- **批量聚合落库**：Worker 端按短码聚合计数再批量写（N 次随机写变 1 次批量写）
- 302 vs 301：为什么统计必须选 302
- 真实 IP 解析：XFF 逐级取第一个非内网 IP
- 过期清理：定时任务 + TTL 双保险
- 压测对比"同步写 vs 异步批写"的 QPS 差距
