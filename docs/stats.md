# Week 6 异步任务与统计：把 N 次随机写变成 1 次批量写

> 本文对应 Week 6。环境同 Week 5（WSL2，MySQL 8.4 + Redis 7.4 in Docker）。
> 数据来自 `scripts/bench_stats.py`，复现命令在文末。

---

## 0. 一句话结论

同一份"记录一次访问"的语义，三种实现方式的 QPS 差 **560 倍**：

| 统计形态 | QPS | P50 | 说明 |
|---|---|---|---|
| A. 同步写（每请求 UPDATE） | 1250 | 71ms | 行锁争用 + 随机写 |
| B. Redis RPUSH（每请求往返） | 4345 | 11ms | 一次网络往返 + 序列化 |
| C. 内存聚合 + 批量 upsert | **705105** | ~0ms | 纳秒级 dict 自增 |

C 的 70 万是**纯计数**的上界（不含 HTTP 栈）。要看端到端：完整服务在统计全开下
跑出 **1111 QPS**，与 Week 5 关闭埋点时的 1200-1450 同区间——
**统计已经不再是瓶颈**，这才是 Week 6 要的结果。

---

## 1. 为什么统计必须离开请求路径

跳转接口的职责是"尽快把 302 发出去"。统计是**旁路信息**：
晚 5 秒落库没人受影响，但它如果拖慢跳转，所有用户都受影响。

一个具体的数：Week 3 的实现是每请求 `LPUSH` 一条记录到 Redis。
本地 Docker 网络下这是 ~0.2ms；跨机房 Redis 就是 1-3ms。
P99 只有 90ms 的服务里，3ms 的固定开销意味着 **3% 的延迟预算**——
为了一份没人实时看的统计。

所以改造的第一步不是"上 Celery"，而是**把 IO 从热路径上拿掉**。

---

## 2. 三级降级：同步写 → 队列 → 内存聚合

很多人第一反应是"用消息队列异步化"。但消息投递本身就是 IO：

```
每请求 LPUSH/投递消息  = 每请求一次 Redis 往返（~0.2ms）
```

十万 QPS 就是两万次/秒的 Redis 写——只是把瓶颈从 MySQL 挪到 Redis。
**真正的优化必须是"减少 IO 次数"，而不是"换个地方做 IO"。**

正确的粒度是**先聚合再批量**：

```
请求 → dict[code] += 1          （纯内存，纳秒）
         ↓  每 5 秒 / 缓冲满
     一条 SQL 批量 upsert         （一次 IO 处理成百上千个短码）
```

200 次访问 1 个热点码 → 1 次 dict 自增 + 1 次批量更新。
200 次访问 200 个不同码 → 1 条 SQL（VALUES 200 行）。

### 为什么不用 Redis 计数器

Redis `INCR` 是原子的、也能聚合，但**每个请求仍是一次网络往返**。
进程内 dict 比它快一个数量级，还省掉"Redis 挂了怎么办"的问题。

代价是多 worker 各自计数。这没问题：写入是
`hit_count = hit_count + delta` 的**原子累加**，
多个 worker 的 delta 叠加是正确的（不是覆盖）。

---

## 3. 聚合表的 schema

```sql
CREATE TABLE url_stat (
    code        CHAR(7) PRIMARY KEY,
    hit_count   BIGINT  NOT NULL DEFAULT 0,
    last_hit_at DATETIME NOT NULL,
    updated_at  DATETIME NOT NULL
);
```

为什么是聚合表而不是明细流水表：
- 每个请求一行明细 → 十万 QPS 就是十万行/秒，MySQL 随机写直接打爆
- 99% 的明细没人看
- "最近访问明细"这个需求 Week 7 由结构化日志承载——日志本来就是
  append-only 流水，不该用一张 OLTP 表重复实现

### upsert 的原子性

```sql
INSERT INTO url_stat (code, hit_count, last_hit_at, updated_at)
VALUES (:code, :delta, NOW(), NOW())
ON DUPLICATE KEY UPDATE
    hit_count = hit_count + VALUES(hit_count),   -- 累加，不是覆盖
    last_hit_at = VALUES(last_hit_at),
    updated_at = NOW()
```

`hit_count + VALUES(hit_count)` 是关键：多 worker 并发 flush 同一个短码时，
计数是叠加的。若写成 `hit_count = VALUES(hit_count)` 就会互相覆盖丢计数。

**方言坑**：MySQL 用 `ON DUPLICATE KEY UPDATE`，SQLite（单测替身）用
`ON CONFLICT(code) DO UPDATE`。两种 SQL 分开写，由 `is_sqlite` 显式选择——
不从 sessionmaker 内部反射方言（那是内部结构，版本升级会静默失效）。

---

## 4. 丢数据的边界（必须说清）

异步统计的代价是"可能丢最近几秒的计数"。三个场景：

| 场景 | 后果 | 缓解 |
|---|---|---|
| 落库失败（DB 短暂不可用） | 数据还在缓冲里，下一轮重试 | `BatchWriter` 失败时 `restore()` 回缓冲 |
| 进程 `kill -9` | 缓冲里未 flush 的计数丢失 | 无法避免；接受（统计精度换延迟） |
| 优雅关闭 | 最后一次 flush 兜底 | `StatsFlusher.stop()` 先停调度再关连接池 |

关闭顺序有讲究：**先 flush 再关连接池**。反过来的话最后一次 flush
拿不到连接，最近几秒的计数白攒。这个顺序写在 `app/main.py` 的 lifespan 里。

---

## 5. 为什么 Celery 之外还需要进程内调度器

Celery worker 与 uvicorn 是**不同进程**，内存里的 `LocalCounter` 不共享。
Web 进程攒的计数必须由它自己落库；Celery beat 只能触发 worker 进程里的任务，
对 Web 进程的缓冲一无所知。

所以分工是：

```
Web 进程   → StatsFlusher（asyncio 后台任务，每 5s 或缓冲满时 flush）
Celery     → 孤儿统计清理（每小时）+ beat 定时保险
```

这不是重复设计，是"进程内缓冲"这个前提的必然结果。

### Celery 的配置取舍

- `worker_prefetch_multiplier=1`：flush 是批量写，预取多个不会更快，
  故障时只会丢更多未确认任务
- `task_acks_late=True` + **不重试**：失败的数据已在进程内缓冲里（restore 过），
  让 Celery 重试同一批反而重复计数
- `task_time_limit=30`：单个 flush 超过 30s 说明 DB 有问题，杀掉比堆积好

---

## 6. 302 vs 301：统计的正确性前提

这是路线图里点名要讲的一点，也是**很多人会踩的坑**：

| 状态码 | 浏览器行为 | 对统计的影响 |
|---|---|---|
| 301 永久重定向 | **永久缓存**，之后不再请求服务端 | 第二次访问起全部丢失，统计彻底失真 |
| 302 临时重定向 | 每次都回来请求 | 每次访问都能被计数 |

短链服务要统计，就必须用 **302**。代价是每次访问都走一遍服务端——
但这恰恰是短链服务的价值所在（否则没法做统计和跳转策略）。
301 只适合"确定永不变更"的重定向（比如 http→https 的域名级跳转）。

本项目在 `app/api/shortlink.py` 用的是 302，并用测试锁住：
`test_redirect_302_headers` 断言状态码是 302 且响应不带长 `max-age`。

---

## 7. 真实 IP 解析：为什么不是取 XFF 第一个

`X-Forwarded-For` 是**客户端可伪造**的，格式：

```
X-Forwarded-For: <客户端可以随便写>, <Nginx 追加的真实 IP>
```

Nginx 的 `$proxy_add_x_forwarded_for` 在已有值**后面追加** `$remote_addr`。
所以最左边完全不可信——攻击者发 `X-Forwarded-For: 1.2.3.4`，
Nginx 变成 `1.2.3.4, 真实IP`，取第一个就拿到伪造值。

**正确做法：从右往左扫，跳过内网/私有地址，取第一个非内网 IP。**
那些内网地址是我们自己的代理链（Docker 172.17+、回环、10/8、192.168/16），
左边的是攻击者伪造的，我们不看。

实现在 `app/services/client_ip.py`，带 8 个用例的自检
（`python -m app.services.client_ip`），核心安全断言：
`client_ip_from_xff("9.9.9.9, 203.0.113.42") == "203.0.113.42"`。

### 这个方法何时失效

- 攻击者直连服务（绕过 Nginx）→ 还配了 `trust_proxy` 逻辑就会误判
- 攻击者本身在内网

所以生产上还要配合：只接受可信反代网段的连接（防火墙/安全组），
或使用 TCP 层的 PROXY protocol（无法伪造）。本文实现的是
"在 Nginx 反代后面"这个前提下的正确解。

---

## 8. 过期清理：定时任务 + TTL 双保险

两件事分开做：

1. **url_stat 的孤儿行**：`cleanup_stale_stats` 每小删一次
   `last_hit_at < now - 90 天` 的行。防止表随短码数量无限增长。
2. **短链本身的过期**：Week 7 会加 `expires_at` 字段，
   届时 `url_map` 的过期行要级联删 `url_stat`（当前 schema 还没这字段，
   先不做——不预留"想象中的需求"）。

**SQL 方言坑**：`INTERVAL :days DAY` 里的 `:days` 是标识符位置而非值位置，
MySQL 不接受参数绑定，SQLite 根本没有 INTERVAL 类型。
正确做法是在 Python 侧算好 `cutoff` 时间点再传参——两种方言都成立。
这是写代码时差点踩进去的坑，记在这里。

---

## 9. 配置项速查

| 环境变量 | 默认 | 作用 |
|---|---|---|
| `HITS_RECORD_ENABLED` | true | 统计总开关（压测时可关掉做对照） |
| `STATS_FLUSH_INTERVAL_SECONDS` | 5.0 | 缓冲落库周期 |
| `STATS_FLUSH_THRESHOLD` | 1000 | 缓冲里不同短码数触顶提前落库 |
| `STATS_MAX_CODES` | 10000 | 缓冲键数硬上界（防内存被撑爆，敌人可控输入） |
| `STATS_CLEANUP_INTERVAL_SECONDS` | 3600 | 清理任务周期 |
| `STATS_RETENTION_DAYS` | 90 | 统计保留天数 |

---

## 10. 复现

```bash
docker compose up -d && uv run alembic upgrade head

# 三种统计形态的对照（A 同步写 / B Redis / C 内存聚合）
uv run python -m scripts.bench_stats

# 端到端验证（起服务 → 访问 → 等 flush → 查统计）
STATS_FLUSH_INTERVAL_SECONDS=2 PORT=8010 uv run python -m app.runtime &
C=$(curl -s -X POST localhost:8010/api/shorten -H 'Content-Type: application/json' \
     -d '{"url":"https://example.com/x"}' | sed 's/.*"code":"\([^"]*\)".*/\1/')
for i in $(seq 5); do curl -s -o /dev/null localhost:8010/$C; done
sleep 4 && curl -s localhost:8010/api/stats/$C      # → hit_count: 5

# 真实 IP 解析自检
uv run python -m app.services.client_ip
```

---

## 11. 面试素材（本周新增四个故事）

1. **"统计怎么不拖慢跳转"** —— 三级对比：同步 UPDATE 1250 QPS →
   Redis RPUSH 4345 → 内存聚合 70 万（纯计数）。核心不是"用队列"，
   而是**减少 IO 次数**：队列只是把瓶颈从 MySQL 挪到 Redis。
2. **"XFF 取哪个 IP"** —— 从右往左扫、跳过内网段。取第一个是教科书级错误，
   攻击者可以随意伪造最左值。能说清"这个方法在什么前提下成立"（Nginx 反代后面）
   比背结论更有价值。
3. **"302 还是 301"** —— 301 被浏览器永久缓存，统计从第二次访问起全丢。
   短链要统计就必须 302。这是"技术选择服务于业务目标"的典型例子。
4. **"异步统计会丢数据吗"** —— 说清三个边界：落库失败回缓冲重试、
   kill -9 丢最近几秒、优雅关闭靠 lifespan 顺序兜底。
   能主动讲清代价的方案才是可信的方案。
