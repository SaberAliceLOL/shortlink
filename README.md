# ShortLink

**一个把"简单业务"做成"技术纵深"的短链服务。**

两个接口：长链换短码、短码 302 跳转。剩下的全部精力投入一个问题——
**怎么让它扛住更高的并发，并且扛得可解释、可观测、可复现。**

[![CI](https://github.com/SaberAliceLOL/shortlink/actions/workflows/ci.yml/badge.svg)](https://github.com/SaberAliceLOL/shortlink/actions/workflows/ci.yml)
![Python](https://img.shields.io/badge/Python-3.12-3776AB?logo=python&logoColor=white)
![FastAPI](https://img.shields.io/badge/FastAPI-0.115-009688?logo=fastapi&logoColor=white)
![MySQL](https://img.shields.io/badge/MySQL-8.4-4479A1?logo=mysql&logoColor=white)
![Redis](https://img.shields.io/badge/Redis-7.4-DC382D?logo=redis&logoColor=white)
![Coverage](https://img.shields.io/badge/coverage-91%25-brightgreen)
![Tests](https://img.shields.io/badge/tests-168-blue)

```bash
curl -X POST http://101.200.80.105/api/shorten \
  -H 'Content-Type: application/json' \
  -d '{"url":"https://github.com/SaberAliceLOL/shortlink"}'
# {"code":"101Yp","short_url":"http://101.200.80.105/101Yp","long_url":"https://github.com/..."}

curl -i http://101.200.80.105/101Yp    # 302 → 原始长链
```

> 线上实例跑的是 Week 3 版本（缓存层已上线）；缓存分层、异步统计、Prometheus
> 指标在 `main` 分支，需按下方步骤自行部署。

---

## 性能

Locust 端到端，100 并发，Zipf(1.0) 热点分布（前 5% 短码吃掉大头流量），每档 30 秒。
本机 WSL2（16 核，MySQL/Redis 在 Docker 内），**非云服务器数据**。

| 优化步骤 | QPS | P50 | P99 | 失败 |
|---|---|---|---|---|
| 基线（无缓存） | 501 | 80ms | 770ms | 0 |
| + Redis Cache Aside（逻辑过期） | 998 | 56ms | 140ms | 0 |
| + 进程内 L1 LRU（命中率 96.9%） | 1104 | 39ms | 140ms | 0 |
| + 惰性 session + 连接池调优 | **1449** | **26ms** | **88ms** | 0 |

数字不是重点，**因果链**才是：

```
加 L1 → 回源从"稳定 4%"变成"突发 100 并发"
      → 连接池 10+20 被打穿（QueuePool timeout，220 个请求失败）
      → 池调到 20+40 → 1449 QPS
```

中间还有一步：py-spy 火焰图发现 `Session.__init__` 占热路径 ~7%，而 96% 的请求
根本用不到 session → 改成惰性创建 → 才暴露出连接池的突发容量不足。

**优化会移动瓶颈。** 只看最后一步会得出"调大连接池就能翻倍"的错误结论。

完整数据、四个真实事故、复现命令：[docs/bench.md](docs/bench.md)。

---

## 架构

```
                    ┌─────────────┐
   公网 80 ────────►│   Nginx     │  反代 / XFF 透传 / 拒绝公网访问 /metrics
                    └──────┬──────┘
                           ▼
              ┌────────────────────────────┐
              │  FastAPI（uvicorn × 2）     │
              │                            │
              │  ① L1 进程内 LRU            │ ~96.9% 命中，零网络往返
              │        │ miss               │
              │  ② 水位前置过滤             │ ID > 已分配水位 → 直接 404
              │        │                    │
              │  ③ Redis（L2）              │ 逻辑过期 + 熔断降级
              │        │ miss               │
              │  ④ MySQL 回源               │ 惰性 session，按需开
              └────────────┬───────────────┘
                           │ 命中计数（进程内 dict，纳秒级）
                           ▼
              ┌────────────────────────────┐
              │  每 5s 批量落库             │ 一条 upsert 处理成百个短码
              │  → url_stat 聚合表          │
              └────────────────────────────┘

  旁路：Prometheus ◄── /metrics      Grafana（SSH 隧道，不暴露公网）
        Celery worker/beat ── 孤儿统计清理 / 定时保险
```

**读路径三级过滤**，越靠前越便宜。**写路径**：号段发号器（内存发号）
→ MySQL → 预热 Redis（**不**预热 L1，理由见下）。

---

## 技术要点

<details>
<summary><b>水位守卫替代布隆过滤器</b>——标准答案 ≠ 这个场景的答案</summary>

短码是 `Base62(自增 ID)`，键空间严格单调。于是判断"是否存在"有一个
极便宜的方式：`ID > 已分配 max_id` → 一定不存在。

O(1) 内存（两个整数）、零假阴性、不用预热。布隆过滤器的优势是"任意键空间"，
在这里用不上；它的代价（预热、内存随数据线性增长、重建）却全在。

但它只挡得住"未来号"，挡不住"号段内空洞"（号段已分配但号未发完）——
后者只能靠负缓存。两类必须分开测：

| 场景 | 无防护 | 负缓存 | 负缓存 + 水位过滤 |
|---|---|---|---|
| 未来号 | 1331 QPS / 2000 回源 | 5365 / 100 | **34274 / 0** |
| 号段内空洞 | 1391 / 2000 | 4950 / 100 | 5431 / 100 |

</details>

<details>
<summary><b>逻辑过期而非互斥锁</b>——但要说清它何时失效</summary>

两种都实现了，压测对比：

| 场景 | 无保护 | 互斥锁 | 逻辑过期 |
|---|---|---|---|
| 冷启动（无旧值） | 4193 / 回源 100 | 4620 / **1** | 4302 / 100（**退化**）|
| 过期瞬间 | 4479 / 100 | 5357 / **1**，P99 82ms | **6905** / **1**，P99 **19ms** |

短链不可变（无编辑接口），旧值不会"错"只会"旧"，所以选逻辑过期。
**前提是数据不可变**——一旦加"修改 URL"接口，就必须换回互斥锁。

能说清"这个选择什么时候会失效"，比记住结论有价值。

</details>

<details>
<summary><b>多级缓存</b>——真正价值在故障路径，不在那 17ms</summary>

| 配置 | QPS | P50 | L1 命中率 |
|---|---|---|---|
| 仅 L2（Redis） | 998 | 56ms | — |
| L1 + L2 | 1104 | 39ms | 96.9% |

比 17ms 更重要的是：**Redis 挂掉时 L1 里的热点照常服务**——降级不掉速。
单级缓存在故障场景没有任何缓冲。

两条设计约束（都是测试抓出来的）：
- **L1 只存正结果**：负缓存进了各 worker 进程内存就无法跨进程失效，
  新建链接会被别的 worker 判 404——正确性事故。
- **`store()` 不预热 L1**：预热会短路逻辑过期的 stale 检测，
  旧值在 L1 的 TTL 内一直"合法"，后台刷新轮不到发生。

</details>

<details>
<summary><b>异步统计</b>——"异步"不等于快，减少 IO 次数才是</summary>

| 统计形态 | QPS | P50 |
|---|---|---|
| 同步写（每请求 UPDATE） | 1250 | 71ms |
| Redis RPUSH（每请求一次往返） | 4345 | 11ms |
| **内存聚合 + 批量 upsert** | **705105** | ~0 |

很多人第一反应是"上消息队列"。但消息投递本身就是 IO——每请求投递一条，
只是把瓶颈从 MySQL 挪到 Redis。十万 QPS 就是两万次/秒的 Redis 写。

正确粒度是先聚合再批量：`dict[code] += 1`（纳秒）→ 每 5s 一条 upsert
处理成百个短码。差 **560 倍**。

代价主动讲清：落库失败回缓冲重试、`kill -9` 丢最近几秒、
优雅关闭靠 lifespan 顺序兜底（**先刷缓冲，再关连接池**）。

</details>

<details>
<summary><b>XFF 取第一个 IP 是教科书级错误</b></summary>

`X-Forwarded-For` 客户端可伪造，Nginx 的 `$proxy_add_x_forwarded_for`
在**末尾追加**：

```
攻击者发:     X-Forwarded-For: 9.9.9.9
到服务端变成:  X-Forwarded-For: 9.9.9.9, 203.0.113.42
```

取第一个就拿到伪造值。正确做法：**从右往左扫，跳过内网段**
（10/8、172.16/12、192.168/16、回环），第一个非内网 IP 才是可信的。

前提是"在 Nginx 反代后面"。绕过反代直连时它会失效——能说清前提
比背做法重要。

</details>

<details>
<summary><b>302 而非 301</b>——这决定了统计能不能做</summary>

301 会被浏览器**永久缓存**，第二次访问起不再请求服务端，统计从第二次起全丢。
短链要统计就必须 302。这是"技术选择服务于业务目标"的典型例子。

</details>

<details>
<summary><b>指标用 Histogram 而非 Summary</b>——多 worker 下的口径问题</summary>

Summary 在**每个进程内**算分位，多 worker 时无法合并（worker A 的 P99 是 50ms、
B 是 200ms，取平均没有意义）。Histogram 的桶是累加计数器，跨实例可直接求和，
Prometheus 侧 `histogram_quantile()` 才是真 P99。

标签只用有界维度：`code` 当标签会产生 62^7 量级的时间序列
（cardinality explosion），所以 `route` 用模板 `/{code}`。

</details>

<details>
<summary><b>request_id 走 ContextVar 而非参数</b></summary>

参数传递会污染从路由到 service 到 cache 到 DB 的每一层签名，而且
**SQLAlchemy / redis 这些第三方库根本传不进去**。ContextVar 是 asyncio 原生的
上下文隔离机制，按协程隔离，并发请求不串 ID。上游有 `X-Request-ID` 就复用
（分布式追踪前提），并回传响应头（用户报障时能一把捞出全链路日志）。

</details>

---

## 快速开始

### 本地启动

```bash
git clone git@github.com:SaberAliceLOL/shortlink.git && cd shortlink
docker compose up -d                    # MySQL 8.4 + Redis 7.4
uv sync                                 # 依赖（需先装 uv）
uv run alembic upgrade head             # 建表 + 初始化发号器号段
uv run uvicorn app.main:app --reload    # http://localhost:8000/docs
```

### 跑测试

```bash
uv run pytest                           # 168 个测试，覆盖率 91%（门槛 80%）
```

### 复现压测

```bash
uv run python -m scripts.seed_bench --count 2000      # 造 2000 个短码
uv run python -m scripts.bench_cache                  # 进程内：策略 × 三种缓存异常
uv run python -m scripts.bench_http                   # HTTP 层：uvloop 对比
uv run python -m scripts.bench_stats                  # 统计形态三选一对照

# 端到端（Locust）
CACHE_ENABLED=true CACHE_STRATEGY=logical_expire LOCAL_CACHE_MAXSIZE=10000 \
  DB_POOL_SIZE=20 DB_MAX_OVERFLOW=40 HITS_RECORD_ENABLED=false \
  PORT=8002 uv run python -m app.runtime &
SCENARIO=read_hot uv run locust -f scripts/locustfile.py --headless \
  -u 100 -r 20 -t 30s -H http://localhost:8002 --csv out

# 火焰图（压测进行中另开窗口）
uv run py-spy record --pid <pid> --duration 15 --rate 100 --format speedscope -o profile.json
```

### 生产部署

```bash
cp .env.prod.example .env.prod    # 改密码与 PUBLIC_HOST
bash scripts/deploy.sh            # 构建 → 迁移 → 启动 → 冒烟 → 监控栈
```

幂等，可重复执行。`SKIP_BUILD=1` 复用已加载镜像，`WITH_MONITORING=0` 跳过监控栈。

---

## API

| 接口 | 说明 |
|---|---|
| `POST /api/shorten` | 长链换短码 → `{code, short_url, long_url}` |
| `GET /{code}` | 302 跳转 + 埋点（进程内计数，5s 后批量落库） |
| `GET /api/stats/{code}` | 单链访问统计（读 `url_stat` 聚合表） |
| `GET /health` | 健康检查 |
| `GET /metrics` | Prometheus 抓取端点（公网拒绝） |
| `GET /internal/cache-stats` | 单进程缓存状态快照（排查用） |
| `GET /` | 服务首页 |

---

## 可观测性

- **Prometheus**：15s 抓取 `/metrics`，保留 7 天，不映射宿主机端口
- **Grafana**：7 面板（QPS / 延迟分位 / 缓存分层 / 回源与穿透 / 熔断 /
  统计积压 / 命中率），仅监听 `127.0.0.1:3000`
- **告警**：7 条规则，每条带 runbook

```bash
ssh -L 3000:localhost:3000 <server>     # 然后浏览器开 http://localhost:3000
```

日志是单行 JSON（`APP_ENV=prod`），带 `request_id` 与 `client_ip`：

```bash
docker logs shortlink-prod-app --tail 100 | grep '"level": "ERROR"'
docker logs shortlink-prod-app --tail 1000 | grep '<request_id>'   # 串起一次请求
```

---

## 设计决策记录

| # | 决策 | 理由 |
|---|---|---|
| 1 | 号段式自增 ID + Base62 | 不依赖 DB 自增锁；全局唯一且递增，利于聚簇索引顺序写 |
| 2 | 短码列 `utf8mb4_bin` | Base62 区分大小写；默认 `unicode_ci` 会让 `1012w` 与 `1012W` 撞主键 |
| 3 | 水位守卫而非布隆过滤器 | 键空间单调，O(1) 内存、零假阴性、免预热 |
| 4 | 逻辑过期而非互斥锁 | 短链不可变；过期瞬间 P99 19ms vs 82ms |
| 5 | Redis 是加速器不是数据源 | 所有 Redis 调用吞异常 + 降级查库；过滤器故障必须**放行** |
| 6 | 写入路径主动覆盖负缓存 | 短码可预测，攻击者能提前把 404 预埋到未生成的号上 |
| 7 | L1 只存正结果 | 负缓存无法跨进程失效，进 L1 会误杀新链接 |
| 8 | 跳转路径惰性开 session | 火焰图显示 Session 构造占热路径 7%，而 >96% 请求用不到它 |
| 9 | 连接池 20+40 | L1 让回源变成突发，100 并发冷启动打穿 30 连接上限 |
| 10 | 统计走内存聚合 + 批量 upsert | 每请求投递消息只是把瓶颈从 MySQL 挪到 Redis；实测差 560 倍 |
| 11 | 统计用聚合表而非明细流水 | 十万 QPS 的明细就是十万行/秒随机写，且 99% 没人看 |
| 12 | 302 而非 301 | 301 被永久缓存，统计从第二次访问起全丢 |
| 13 | XFF 从右往左扫 | 最左值客户端可伪造，Nginx 只在末尾追加 |
| 14 | Histogram 而非 Summary | 多 worker 下 Summary 的分位无法合并且算不出整体 P99 |
| 15 | request_id 走 ContextVar | 第三方库传不进参数；按协程隔离不串 ID |
| 16 | Grafana 只绑回环 | 一个人用的面板不值得维护第二套认证与 TLS |
| 17 | 告警只报结果不报原因 | 不报 CPU（报错误率/延迟），低命中率告警带流量条件避免冷启动误报 |

---

## 项目结构

```
shortlink/
├── app/
│   ├── api/                      # 路由：只管 HTTP 形状（状态码/Location 头）
│   ├── core/
│   │   ├── config.py             #   Pydantic Settings：所有策略可配（压测要控制变量）
│   │   ├── deps.py               #   依赖注入装配
│   │   ├── metrics.py            #   Prometheus 指标（Histogram + 有界标签）
│   │   └── logging.py            #   JSON 日志 + request_id 中间件
│   ├── models/                   # url_map / segment_alloc / url_stat
│   ├── services/
│   │   ├── base62.py             #   编码 + 格式校验
│   │   ├── idgen.py              #   号段发号器（内存发号，耗尽才碰 DB）
│   │   ├── cache.py              #   Cache Aside + 逻辑过期/互斥锁 + 熔断降级
│   │   ├── local_lru.py          #   L1 进程内 LRU（TTL + 惰性过期 + 分层统计）
│   │   ├── prefilter.py          #   水位守卫 + 布隆（对比实现）
│   │   ├── hit_counter.py        #   访问计数聚合（内存 dict + 批量 upsert）
│   │   ├── stats_scheduler.py    #   后台批量落库
│   │   ├── client_ip.py          #   XFF 真实 IP 解析
│   │   └── shortlink_service.py  #   三级过滤编排
│   ├── tasks.py                  # Celery：统计 flush / 孤儿清理
│   └── main.py                   # 入口（路由注册顺序有讲究）
├── alembic/versions/             # 建表 → 号段种子 → 排序规则 → url_stat
├── scripts/
│   ├── bench_cache.py            #   进程内对照：策略 × 三种缓存异常
│   ├── bench_http.py             #   HTTP 层：uvloop / 策略对比
│   ├── bench_stats.py            #   三种统计形态对照
│   ├── locustfile.py             #   Locust（Zipf 热点、多场景）
│   ├── seed_bench.py             #   压测数据准备
│   └── deploy.sh                 #   幂等部署
├── deploy/
│   ├── nginx.conf                #   反代 / XFF / 拒绝公网 /metrics
│   ├── prometheus.yml            #   抓取配置
│   ├── alerts.yml                #   7 条告警（每条带 runbook）
│   └── grafana/                  #   数据源 / 看板 provisioning
├── tests/                        # 168 个测试，覆盖率 91%
└── docs/
    ├── cache.md                  # 三种缓存异常 + 实测数据
    ├── bench.md                  # 压测与优化（Locust + py-spy + 连接池）
    ├── stats.md                  # 异步统计（批量聚合 + XFF + 302）
    ├── observability.md          # 指标口径 / 告警设计
    ├── article.md                # 对外技术文章（四次优化与四个事故）
    ├── weekly/                   # 每周周报（卡点与面试素材）
    └── README-study.md           # 完整学习版 README（本项目全记录）
```

---

## CI

三道门，全部在 GitHub Actions 上跑：

| Job | 内容 |
|---|---|
| `lint-test` | ruff / black / mypy / pytest，覆盖率门槛 80% |
| `config-check` | compose 语法 / promtool 校验告警 / Grafana JSON / `nginx -t` |
| `build-image` | 构建镜像 + 容器内 import 全部模块（防 Dockerfile 改坏） |

`config-check` 是刻意加的：告警规则写错了，只在告警该触发时才发现——
那时候已经错过一次故障了。

---

## 已知取舍

诚实记录，不是缺陷清单：

- **线上实例跑 Week 3 版本**（缓存层），分层缓存/异步统计/指标在 `main` 分支。
  2C 小机器的镜像分发走 `docker save` + `scp`。
- **压测数字来自本机 WSL2**，不是云服务器。云上 2C1.6G 的绝对值会低不少，
  但优化方向的相对收益（缓存、批量、连接池）不变。
- **统计有 5 秒级延迟**（进程内缓冲批量落库的固有代价）。
- **单机部署**，没有做多实例号段协调（发号器支持，但没上多机）。

---

## 文档

技术细节都在 `docs/`，按主题：

- [缓存层：三种异常、两种击穿策略与实测数据](docs/cache.md)
- [压测与优化：Locust 基线、py-spy 火焰图、连接池困境](docs/bench.md)
- [异步统计：把 N 次随机写变成 1 次批量写](docs/stats.md)
- [可观测性：多 worker 下的指标口径与告警设计](docs/observability.md)
- [技术文章：四次优化与四个事故](docs/article.md)

---

<p align="center"><sub>业务极简，技术纵深。每个数字都能复现，每个决策都能解释。</sub></p>
