"""Prometheus 指标（Week 7）。

## 为什么需要它（以及为什么不能只靠进程内计数）

Week 3-6 的计数（cache-stats 端点）有一个致命的局限：**只在单个进程内**。
生产是多 worker 部署，每个 worker 各有一份计数，运维视角看到的永远是
"某个 worker 的局部真相"。Prometheus 拉取模式天然解决这个问题：
每个 worker 暴露 `/metrics`，Prometheus 按 instance 分别采集再聚合。

## 指标设计的三条原则

1. **只暴露有决策价值的指标**。每一个指标都应该能回答"如果它异常，我该做什么"。
   所以不导出 `cache_hits_total`（绝对值没有意义），而导出配合 QPS 的
   命中率与回源速率。
2. **标签维度克制**。`code` 绝不能当标签——短码是无限的，会产生高基数
   （cardinality explosion），直接把 Prometheus 内存打爆。
   只按有界的维度打标签：`strategy`（3 种）、`result`（hit/miss/negative）。
3. **计数器命名带 `_total` 后缀**，直方图带 `_seconds`/`_bytes` 后缀，
   这是 Prometheus 的约定，告警规则与 Grafana 面板都依赖它。

## 为什么用直方图而不是摘要（Summary）

Summary 的分位数在**每个进程内**计算，多 worker 时无法合并（各算各的 P99，
再取平均没有意义）。Histogram 的桶是累加计数器，跨 instance 可以直接求和，
由 Prometheus 侧的 `histogram_quantile()` 统一算分位。多 worker 部署必须用 Histogram。

桶边界按"短链跳转实际延迟"设计：绝大多数请求 1-50ms（L1 命中），
回源 50-200ms，异常 200ms+。前密后疏。
"""

from __future__ import annotations

from prometheus_client import Counter, Gauge, Histogram

# ---- HTTP 层 ----------------------------------------------------------------

# 请求总量：按路由与状态码分。route 用路由模板（"/{code}"）而不是实际路径——
# 实际路径含短码，是无限高基数，绝对不能用。
HTTP_REQUESTS = Counter(
    "shortlink_http_requests_total",
    "HTTP 请求总数",
    ["route", "method", "status"],
)

# 跳转延迟：桶边界覆盖从 L1 命中到回源慢查询的全范围
REDIRECT_LATENCY = Histogram(
    "shortlink_redirect_latency_seconds",
    "短链跳转延迟",
    buckets=(0.001, 0.002, 0.005, 0.01, 0.02, 0.05, 0.1, 0.2, 0.5, 1.0, 2.0, 5.0),
)

# 生成接口延迟：写路径，比读慢一个量级
SHORTEN_LATENCY = Histogram(
    "shortlink_shorten_latency_seconds",
    "短码生成延迟",
    buckets=(0.005, 0.01, 0.02, 0.05, 0.1, 0.2, 0.5, 1.0, 2.0, 5.0),
)

# ---- 缓存分层 ---------------------------------------------------------------

# 每次缓存查询的结果：L1/L2 命中、负缓存、回源 miss
CACHE_LOOKUPS = Counter(
    "shortlink_cache_lookups_total",
    "缓存查询结果分布",
    ["layer", "result"],  # layer: l1/l2; result: hit/miss/negative/stale
)

# 真正回源（查库）的次数。这是"缓存有效性的最终指标"——
# 命中率再高，只要回源数没降，缓存就没起作用。
DB_LOADS = Counter(
    "shortlink_db_loads_total",
    "回源查库次数",
)

# 熔断状态：1 = 打开（Redis 故障中），0 = 关闭
CACHE_BREAKER_OPEN = Gauge(
    "shortlink_cache_breaker_open",
    "缓存熔断是否打开（1=打开）",
)

# 前置过滤器拒绝数（穿透防护）
PREFILTER_REJECTIONS = Counter(
    "shortlink_prefilter_rejections_total",
    "前置过滤器拒绝的短码数",
    ["strategy"],
)

# ---- 统计链路 ---------------------------------------------------------------

# 已落库的访问计数（按短码批次数计，不是访问数——避免高基数）
STATS_FLUSHES = Counter(
    "shortlink_stats_flushes_total",
    "访问统计落库批次数",
)

# 缓冲中待落库的短码数。**这是最有价值的一个指标**——
# 持续升高意味着 flush 跟不上，DB 可能有问题；它是"队列积压"的等价物。
STATS_PENDING_CODES = Gauge(
    "shortlink_stats_pending_codes",
    "访问统计缓冲中待落库的短码数",
)

STATS_FLUSH_FAILURES = Counter(
    "shortlink_stats_flush_failures_total",
    "访问统计落库失败次数",
)

# ---- 业务层 ----------------------------------------------------------------

SHORTEN_CREATED = Counter(
    "shortlink_shorten_created_total",
    "成功创建的短链数",
)

REDIRECTS = Counter(
    "shortlink_redirects_total",
    "成功跳转次数",
    ["result"],  # ok / not_found / invalid
)


def render_metrics() -> bytes:
    """序列化为 Prometheus 文本格式。给 /metrics 端点和测试用。"""
    from prometheus_client import CONTENT_TYPE_LATEST, generate_latest

    _ = CONTENT_TYPE_LATEST
    return generate_latest()
