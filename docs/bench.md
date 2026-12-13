# Week 5 压测与优化：Locust 基线、多级缓存收益与 py-spy 定位

> 本文对应 Week 5。环境：WSL2（16 核），uvicorn 单 worker，
> MySQL 8.4 + Redis 7.4 跑在 Docker。负载：Locust 100 并发，
> Zipf(1.0) 热点分布（前 5% 短码吃掉大头流量），30s 每场景。
> 所有数字两轮以上可复现。复现命令在文末。

---

## 0. 结论速览

| 优化步骤 | QPS | P50 | P99 | 失败 | 说明 |
|---|---|---|---|---|---|
| 基线（无缓存，池 10+20） | 501 | 80ms | 770ms | 0 | 每请求一次 MySQL |
| + Redis Cache Aside（逻辑过期） | 998 | 56ms | 140ms | 0 | 回源只剩个位数 |
| + 本地 L1 LRU | 1104 | 39ms | 140ms | 0 | L1 命中率 96.9% |
| + 惰性 session（py-spy 产出） | 455→1449* | 26ms | 88ms | 0 | *见"连接池"一节，前面还有一次翻车 |

**最大的单步收益不是 L1，而是"连接池配对"**——这是压测打出来的真瓶颈，
不是凭直觉猜的。整个链条：py-spy 火焰图 → 发现 Session 构造占 7% → 改惰性 session →
压测炸出 `QueuePool` 耗尽 → 池 10+20 调 20+40 → QPS 从 455（故障状态）回到 1449。

---

## 1. 压测方法学：施压端自己会骗人

三个真实踩坑，每一个都让第一版数据完全失效：

### 1.1 Locust 默认跟随重定向

第一轮全量压测：**100% 请求 404、P50 300ms**。
排查链：`curl` 直打是 302 → `httpx` follow 后 example.com 返回 404 →
原来 Locust 的 HttpSession 基于 requests，`allow_redirects` 默认 True——
**所有流量都跟着 302 打到了外网 example.com**。

修法：跳转接口的压测必须 `allow_redirects=False`（scripts/locustfile.py 已修）。
原则：**被测对象是"返回 302"这个动作，不是目标站**。跟随重定向既污染数据，
又把外网 RTT 全部算进延迟——施压端把被测系统完全掩盖了。

这与 Week 3 的"httpx 自己成为瓶颈"是同一类问题的第三次出现：
**压测工具的行为不等于你以为的行为，第一反应永远是先验证施压端。**

### 1.2 环境变量没传进容器

nohup 链式启动时 `DB_POOL_SIZE=20` 写在了命令里但服务没吃到——
`/proc/<pid>/environ` 一查便知（这次排查就是靠它）。教训：
**启动参数必须验证生效**，配置漂移的压测数字一文不值。

### 1.3 WSL 噪声

同一场景两轮差 15%（1449 vs 1240）。结论取多轮中位数，
差出 2 倍以上的才是信号，15% 的波动当噪声处理。

---

## 2. 多级缓存的必要性：数据说话

Week 3 留了一个问题："多级缓存到底值不值得？" Week 5 用数据回答：

### 2.1 正常路径的收益

| 配置 | QPS | P50 | 回源次数（3.5 万请求） |
|---|---|---|---|
| 仅 L2（Redis） | 998 | 56ms | 2 |
| L1+L2 | 1104 | 39ms | 1116† |

† 这轮 L1 未预热（服务重启后 Redis 已有数据，L1 从零填充），
miss 的 1116 次全部回源。L2 起着"兜底回源共享"的作用：
**L1 的 miss 变成 L2 的 hit，不再各自打 MySQL**——这就是多级缓存的意义。

L1 命中率 96.9%：34800/35877 请求在进程内一次字典查找返回，
零网络往返。P50 从 56ms 降到 39ms（Redis 往返是本地 Docker 网络，
真实生产差距会更大——生产 Redis 在独立机器上，往返 1-3ms 起）。

### 2.2 故障路径的收益（这才是 L1 的核心价值）

Redis 挂掉（熔断打开）时：
- 只有 L2：全部请求回源 MySQL，DB 压力瞬间回到无缓存水平
- 有 L1：**热点部分（>95% 流量）照常服务**——进程内缓存不受 Redis 故障影响

"降级不掉速"比"快 17ms"重要得多。单级缓存在故障场景没有任何缓冲，
多级缓存的 L1 是天然的故障缓冲池。

### 2.3 L1 的设计要点（为什么不是随便加个 dict）

1. **只缓存正结果**。负缓存进 L1 是正确性事故：多 worker 各持一份、
   无法互相失效，worker A 刚生成的链接会被 worker B 的本地"不存在"打成 404。
   Redis 层的负缓存不受此限（所有 worker 共享同一键，写入路径主动覆盖）。
2. **TTL 是一致性的上界**。跨进程失效做不到，只能等 TTL——短链不可变，
   这个约束极宽松（本地留 5 分钟旧值无害）。
3. **store() 只预热 L2 不预热 L1**。这是测试抓出来的回归：预热 L1 会短路
   逻辑过期策略的 stale 检测——旧值在 L1 的 TTL 里一直"合法"，
   后台刷新根本轮不到发生。L1 的数据来源只能是读路径。

---

## 3. py-spy：两个真实发现

火焰图（`docs/cached_v2.svg`，speedscope 格式 `docs/cached_speedscope.json`）
采样 100Hz×20s，self-time 前几名：

| 帧 | self 占比 | 说明 |
|---|---|---|
| `_SelectorSocketTransport.write` | 8.5% | 响应回写，正常 |
| `Condition.notify` (Queue.put) | 3.0% | 线程池投递，见下 |
| `_Environ.__getitem__` | 2.7% | 竟然在热路径读环境变量 |
| `MutableHeaders.__delitem__` | 2.7% | 响应头操作 |
| `Session.__init__` + `IdentityMap.__init__` | ~7% | **应用代码里最大的热点** |

### 3.1 发现一：`_Environ.__getitem__` 是 FastAPI 遥测

栈回溯：`FastAPI.__call__ → NativeTelemetry.enabled → get_tracer_provider →
os.environ`。FastAPI 0.115+ 每个请求都检查一次遥测开关（读环境变量）。
**5.6% 的栈上时间花在这个检查上**。框架行为，应用侧无法移除，
但值得知道——版本升级或 monkey patch 可以省掉它（未做：收益不确定，
改框架行为带来的风险更大）。

### 3.2 发现二：Session 构造占热路径 7%——但 96% 的请求用不到它

`get_db` 是 async 生成器依赖，FastAPI 每个请求都完整构造 AsyncSession
（`Session.__init__` + `IdentityMap.__init__`）再销毁。
而 L1/L2 命中（>96%）根本用不到 session。

修法：跳转路由不再 `Depends(get_db)`，`service.resolve(code)` 不带 db，
service 内部**只在真正回源时**才 `async with self._session_factory()`。

```python
# 优化前：每个请求构造 session（即使 L1 命中）
async def redirect(code, db = Depends(get_db), service = ...):
    url = await service.resolve(code, db=db)

# 优化后：命中路径零构造，回源才开
async def redirect(code, service = ...):
    url = await service.resolve(code)   # 内部惰性
```

---

## 4. 连接池：惰性 session 撞出的真瓶颈

惰性 session 上线第一轮压测：**220/14858 请求失败（500/超时）**，
服务端日志：

```
sqlalchemy.exc.TimeoutError: QueuePool limit of size 10 overflow 20 reached,
connection timed out, timeout 5.00
```

这正是配置注释里预言过的公式（`config.py`）：

```
worker 并发 × (pool_size + max_overflow) 要 < 可用连接上限
```

100 并发冷启动 miss 高峰（L1 空、Redis 刚 flush）瞬间要 100 个并发回源，
池 10+20=30 直接打穿，后续请求等 5s 超时。**这不是惰性 session 引入的 bug**——
旧的 `Depends(get_db)` 路径同样要为每个回源请求拿连接，只是 L1 上线后
回源峰值形态变了（更集中的突发）。

修法：`DB_POOL_SIZE=20 DB_MAX_OVERFLOW=40`（MySQL `max_connections=151`，
单 worker 60 连接占 40%）。修完：**1449 QPS / P50 26ms / P99 88ms / 零失败**。

值得记录的因果链：**加 L1 → 回源变成突发 → 突发打穿池 → 池调大 →
QPS 翻倍**。不看全链路只看最后一步，会得出"调池子就能翻倍"的错误结论——
池是瓶颈的前提是缓存先把常态流量挡掉了。

---

## 5. uvloop：第三次测量，结论依旧是"分指标"

| 事件循环 | QPS | P50 | P99 |
|---|---|---|---|
| asyncio + 全优化 | 1449 / 1240（两轮） | 26/34ms | 88ms |
| uvloop + 全优化 | 1269 | 32ms | 100ms |

**uvloop 在本场景无收益甚至略降**（噪声范围内，两轮差距 15% 内）。
与 Week 3 的结论一致：瓶颈在 IO 等待与框架层（solve_dependencies、socket write），
不在事件循环调度。uvloop 的适用场景是海量小包高频连接调度，
这里请求都耗在 Redis/MySQL 网络往返上。

**结论分指标报告**：吞吐没变就明说没变，不硬凑故事。

---

## 6. 压测数据进 README 的口径

- 简历数字采用 **Locust 端到端**：1449 QPS / P99 88ms（全优化，池 20+40）
- "缓存命中率 96.9%（L1）"来自服务端 cache-stats 端点
- 进程内对照（Week 3 bench_cache.py）保留用于策略间逻辑对比，
  不与 HTTP 数字混用（口径不同：一个含 TCP/序列化/框架，一个不含）

---

## 7. 复现

```bash
docker compose up -d
uv run python -m scripts.seed_bench --count 2000   # 压测数据

# 起被测服务（任选一档）：
CACHE_ENABLED=false CACHE_STRATEGY=none LOCAL_CACHE_MAXSIZE=0 HITS_RECORD_ENABLED=false \
  PORT=8001 uv run python -m app.runtime                      # 基线
CACHE_ENABLED=true CACHE_STRATEGY=logical_expire LOCAL_CACHE_MAXSIZE=10000 \
  DB_POOL_SIZE=20 DB_MAX_OVERFLOW=40 HITS_RECORD_ENABLED=false \
  PORT=8002 uv run python -m app.runtime                     # 全优化

# 压测（本地无外网依赖：allow_redirects=False 已在脚本里）：
SCENARIO=read_hot uv run locust -f scripts/locustfile.py --headless \
  -u 100 -r 20 -t 30s -H http://localhost:8002 --csv out

# 火焰图（另开窗口，压测进行中采样）：
uv run py-spy record --pid <服务pid> --duration 15 --rate 100 \
  --format speedscope -o profile.json
```

---

## 8. 面试素材（本周新增四个故事）

1. **"多级缓存的必要性"** —— 用数据回答：正常路径 L1 带来 P50 56→39ms；
   故障路径 L1 让热点在 Redis 挂掉时照常服务。"降级不掉速"才是核心价值，
   延迟收益是附带的。
2. **"压测 100% 失败怎么排查"** —— Locust 默认跟随 302，全流量打到外网。
   排查链：curl 单点验证 → httpx 分辨 follow → 定位 allow_redirects。
   施压端行为不等于你以为的行为。
3. **"讲一个 py-spy 定位的问题"** —— Session 构造占热路径 7%，但 96% 请求
   用不到它。改成惰性后炸出连接池耗尽——**优化会移动瓶颈**，
   每次只改一个变量才看得清因果链：L1 → 回源突发 → 池耗尽 → 池调大 → 翻倍。
4. **"uvloop 值不值得开"** —— 三轮测量（Week 3 两轮 + 本周），结论稳定：
   分指标。QPS 无提升、P99 无改善（本周），此前 P99 82→46ms 的场景是
   socket 等待主导。不同瓶颈形态下结论不同，"什么都没变"也是有效结论。
