# Week 7 可观测性：指标、日志与告警

> 本文对应 Week 7。核心问题不是"装 Prometheus"，
> 而是**多 worker 部署下，怎么让"局部真相"变成"全局真相"**。

---

## 0. 一句话结论

| 层次 | 手段 | 解决什么问题 |
|---|---|---|
| 指标 | Prometheus 拉取 `/metrics` | 多 worker 各一份计数 → 服务端聚合（Histogram 可跨实例求和）|
| 日志 | JSON + request_id | 一次请求穿过 N 个模块 → 一条 grep 串起来 |
| 告警 | 6 条规则，每条带 runbook | 报警之后知道该做什么，而不是只知道"出事了" |

**行数不多，但每一个决定都有代价**：Histogram 比 Summary 占内存、
request_id 走 ContextVar 有微秒级开销、Grafana 只绑回环意味着要看板得开 SSH 隧道。
下面逐条说明为什么值得。

---

## 1. 指标：为什么必须用 Histogram 而不是 Summary

这是 Week 7 最容易做错的一个决定。

| | Summary | Histogram |
|---|---|---|
| 分位数在哪算 | **每个进程内** | Prometheus 侧 |
| 多 worker 能否合并 | **不能**（各算各的 P99，平均无意义） | 桶是累加计数器，可直接求和 |
| 内存/精度 | 客户端维护分位估算 | 固定桶数，精度由桶边界决定 |

生产是 2 个 uvicorn worker。用 Summary 的话：
worker A 的 P99 是 50ms、worker B 的 P99 是 200ms，
Prometheus 只能看到两个独立的分位数——它**无法算出"整体 P99"**。
必须先合并分布。Histogram 的桶就是分布本身，求和后 `histogram_quantile()` 才是真 P99。

### 桶边界怎么定

```python
buckets=(0.001, 0.002, 0.005, 0.01, 0.02, 0.05, 0.1, 0.2, 0.5, 1.0, 2.0, 5.0)
```

依据是 Week 5 的实测分布：
- L1 命中：0.5-2ms（`le="0.002"` 桶就要能分辨）
- L2 命中：2-10ms
- 回源：10-100ms
- 异常：100ms+

**前密后疏**：绝大多数请求落在前几个桶，分辨率必须给够；
长尾只需要知道"是否超过 200ms/500ms"这类阈值。

### 标签的高基数陷阱

```python
# 绝对不要这样写
HTTP_REQUESTS.labels(route=f"/{code}")   # code 是无限值
```

短码空间是 62^7 ≈ 3.5 万亿。每个不同的值都会在 Prometheus 里创建一个
独立的时间序列，**内存直接爆炸**（cardinality explosion）。
所以标签只用**有界维度**：`route` 用路由模板 `/{code}`（3-5 个值）、
`status`（几十个值）、`result`（hit/miss/negative/stale）。

这条在 `RequestContextMiddleware` 里实现：
`route = request.scope.get("route")` 取的是路由对象，它的 `.path` 是模板而不是实际路径。

---

## 2. 日志：request_id 为什么要用 ContextVar

### 不用参数传递的原因

如果 `request_id` 靠函数参数传：

```
路由 → service.resolve() → cache.resolve() → loader() → db.get()
```

每一层签名都要多一个参数。更糟的是 **SQLAlchemy、redis-py 这些第三方库
根本传不进去**——它们不可能知道你的 request_id。

`ContextVar` 是 asyncio 原生的上下文隔离机制：中间件 `set()`，
任意深度的代码 `get()`，且**按协程隔离**——两个并发请求不会串 ID。

### 上游优先

```python
rid = request.headers.get("x-request-id") or new_request_id()
```

优先复用上游的 ID，这是分布式追踪的前提：一次用户请求穿过
Nginx → app → worker，全链路同一个 ID 才能在日志里串起来。
只有最外层服务才生成新 ID。

### 回传响应头

```python
response.headers["X-Request-ID"] = rid
```

一行代码的收益：用户报障时提供 `X-Request-ID`，运维直接
`grep <id> 日志` 拿到全链路。这是"能查"到"好查"的关键一步。

### JSON 的三个细节

1. **`ensure_ascii=False`**：中文直接输出。日志文件的可读性优先于字节数。
2. **reserved 字段过滤**：`LogRecord` 自带 `name`/`levelname`/`pathname` 等
   40 多个属性，必须用白名单排除，否则每条日志都带一堆噪音。
3. **`default=str`**：`extra` 里传了 datetime/UUID 时不至于序列化失败。

---

## 3. 告警：每条都必须能回答"然后呢"

只写了 6 条，每条的结构是：**现象 → 持续时间 → 该做什么**。

| 告警 | 阈值 | 为什么定这个值 |
|---|---|---|
| `ShortLinkDown` | `up == 0`，持续 1m | 1 分钟足够过滤网络抖动，又不至于等到用户投诉 |
| `HighErrorRate` | 5xx > 1%，持续 5m | 1% 是"用户开始有感知"的临界点 |
| `RedirectP99TooHigh` | P99 > 500ms，持续 5m | Week 5 正常值 88ms，500ms 是 5 倍异常 |
| `CacheBreakerOpen` | `== 1`，持续 2m | 熔断本身就是异常状态，不需要长期观察 |
| `CacheHitRateLow` | < 80% 且流量 > 10 req/s | **必须带流量条件**——冷启动期命中率天然低，无流量的低命中率没有意义 |
| `StatsBacklogGrowing` | 积压 > 5000，持续 5m | 缓冲深度就是"队列长度"，5000 对应约 5 个 flush 周期都没消化 |

### 为什么没有 CPU/内存告警

2C 小机器上，CPU 打满的**后果**一定是延迟升高或错误率上升——
那些指标已经有告警了。再加一条 CPU 告警只会产生"CPU 高但服务正常"的噪音。
**告警要报结果，不要报原因。**

### `CacheHitRateLow` 里的 `and` 是关键

```promql
(sum(rate(hit)) + sum(rate(stale))) / sum(rate(total)) < 0.8
  and
sum(rate(total)) > 10
```

没有第二个条件，服务刚启动、只来 1 个请求时就会触发告警。
这类"技术上正确、运维上没用"的告警是最常见的告警疲劳来源。

---

## 4. Grafana：为什么只绑回环

```yaml
ports:
  - "127.0.0.1:3000:3000"
```

Grafana 只监听宿主机回环。要看板就开 SSH 隧道：

```bash
ssh -L 3000:localhost:3000 shortlink-server
# 然后浏览器开 http://localhost:3000
```

**理由**：Grafana 暴露公网意味着要维护另一套认证、另一套 TLS、
另一套升级流程——而它的用户只有一个人（你自己）。
2C 机器的资源应该花在服务本身，不是给监控面板做公网门户。

Prometheus 更进一步：**完全不映射端口**，只在容器网络里被 Grafana 访问。
需要手动查指标时用 `docker compose exec prometheus wget -qO- localhost:9090/api/v1/query?...`。

---

## 5. 一个必须有的指标：统计缓冲积压

`shortlink_stats_pending_codes` 是 Week 6 的进程内缓冲深度。
它的意义等价于"消息队列积压"：

- **持续升高** = flush 跟不上（DB 慢 / 失败重试堆积）
- **归零** = 正常消化

为什么它比"flush 次数"更有用：flush 次数只说明"做过"，积压深度说明
"做完了没有"。这和用"队列长度"而不是"入队次数"监控消息队列是同一个道理。

---

## 6. 配置速查

| 环境变量 | 默认 | 说明 |
|---|---|---|
| `LOG_LEVEL` | INFO | 日志级别 |
| `APP_ENV` | dev | `dev` 输出可读文本，其他值输出 JSON |
| `GRAFANA_ADMIN_PASSWORD` | admin | 在 `.env.prod` 里改 |

生产启动后：

```bash
# 指标（容器内）
docker compose -f docker-compose.prod.yml exec app \
  python -c "import urllib.request; print(urllib.request.urlopen('http://127.0.0.1:8000/metrics').read().decode()[:800])"

# 看板
ssh -L 3000:localhost:3000 shortlink-server
```

---

## 7. 面试素材

1. **"多 worker 下 P99 怎么算"** —— Summary 在每个进程内算分位，无法合并；
   必须用 Histogram（桶是累加计数器），Prometheus 侧 `histogram_quantile` 才是真 P99。
   这是"知道一个工具"和"知道它为什么必须这么用"的区别。
2. **"request_id 怎么在全链路传递"** —— ContextVar 而不是参数：
   第三方库（SQLAlchemy/redis）传不进参数；ContextVar 按协程隔离，
   并发请求不串 ID。上游有 ID 就复用（分布式追踪前提），回传响应头（用户报障时能一把捞出）。
3. **"告警怎么避免疲劳"** —— 只报结果不报原因（不报 CPU，报错误率）；
   低命中率告警必须带流量条件；每条告警带 runbook。
   "技术上正确、运维上没用"的告警是负债。
4. **"为什么 Grafana 不暴露公网"** —— 只有一个人用的面板不值得维护第二套认证与 TLS；
   2C 机器的资源应该花在服务上。能用 SSH 隧道解决的不做公网入口。
