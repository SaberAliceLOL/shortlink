# ShortLink 高并发短链服务

**线上地址：http://101.200.80.105** · 直接可用：

```bash
# 生成短链
curl -X POST http://101.200.80.105/api/shorten \
  -H 'Content-Type: application/json' \
  -d '{"url":"https://github.com/SaberAliceLOL/shortlink"}'
# → {"code":"abcd1","short_url":"http://101.200.80.105/abcd1","long_url":"..."}

# 访问 /abcd1 会 302 跳转回原链
```

> 目标：业务极简、技术纵深足够的短链服务。核心只有两个接口，其余精力全部投入"怎么让它扛更高并发"。
>
> **技术栈**：Python 3.12 · FastAPI · MySQL 8 · Redis 7 · SQLAlchemy 2.0(async) · Alembic · Celery · Prometheus · Docker Compose · Nginx

## 压测结果（Locust 端到端，100 并发）

| 优化步骤 | QPS | P50 | P99 |
|---|---|---|---|
| 基线（无缓存） | 501 | 80ms | 770ms |
| + Redis 缓存（逻辑过期） | 998 | 56ms | 140ms |
| + 进程内 L1 LRU | 1104 | 39ms | 140ms |
| **+ 惰性 session + 连接池调优** | **1449** | **26ms** | **88ms** |

完整数据、因果链与四个真实事故见 [docs/bench.md](docs/bench.md)。
本机 WSL2 数据，非云服务器；复现命令见文末。

## 状态

- [x] Week 0：环境与工程骨架
- [x] Week 1-2：基础功能跑通（生成 + 302 跳转，**已部署上线**）
- [x] Week 3-4：Redis 缓存与三种缓存异常治理 → [技术笔记](docs/cache.md)
- [x] Week 5：压测与优化（Locust + py-spy + 多级缓存）→ [压测笔记](docs/bench.md)
- [x] Week 6：异步统计与批量聚合 → [统计笔记](docs/stats.md)
- [x] Week 7：可观测性（Prometheus / Grafana / 结构化日志 / 告警）→ [可观测性笔记](docs/observability.md)
- [x] Week 8：测试覆盖率 91% / CI 四道门 / 技术文章 → [文章](docs/article.md)

## 架构

```
                        ┌─────────────┐
        公网 80  ───────►│    Nginx    │  反代 / XFF 透传 / 拒绝 /metrics
                        └──────┬──────┘
                               ▼
                    ┌──────────────────────┐
                    │  FastAPI (uvicorn×2) │
                    │  ┌────────────────┐  │
                    │  │ request_id 中间件│  │  JSON 日志 + HTTP 指标
                    │  └───────┬────────┘  │
                    │          ▼           │
                    │  ① L1 进程内 LRU     │  ~96.9% 命中，零网络往返
                    │          │ miss      │
                    │          ▼           │
                    │  ② 水位前置过滤      │  ID > 水位 → 直接 404
                    │          │           │
                    │          ▼           │
                    │  ③ Redis (L2)        │  逻辑过期 + 熔断降级
                    │          │ miss      │
                    │          ▼           │
                    │  ④ MySQL 回源        │  惰性 session，按需开
                    └──────────┬───────────┘
                               │ 命中计数（内存 dict，纳秒）
                               ▼
                    ┌──────────────────────┐
                    │  后台批量落库 (5s)    │  一条 upsert 处理成百短码
                    │  → url_stat 聚合表    │
                    └──────────────────────┘

    旁路：Prometheus ◄── /metrics        Grafana（SSH 隧道）
          Celery worker/beat ── 统计清理 / 定时保险
```

**读路径三级过滤**（越靠前越便宜）：L1 → 前置过滤 → Redis → MySQL。
**写路径**：号段发号器（内存发号）→ MySQL → 预热 Redis（不预热 L1）。

## 快速开始

### 本地开发（Windows + WSL）

```bash
docker compose up -d                    # 起 MySQL + Redis
uv sync                                 # 安装依赖
uv run alembic upgrade head             # 建表 + 初始化发号器号段
uv run uvicorn app.main:app --reload    # 开发服务器，http://localhost:8000/docs
```

跑测试（含覆盖率门槛）：

```bash
uv run pytest                           # 168 个测试，覆盖率 91%
```

### 生产部署（服务器一键起）

```bash
cp .env.prod.example .env.prod   # 改密码与 PUBLIC_HOST
bash scripts/deploy.sh           # build → 迁移 → 启动 → 冒烟 → 监控栈
```

`deploy.sh` 幂等，可重复执行。它做五件事：构建镜像、起 MySQL/Redis、等 healthy、
跑 `alembic upgrade head`、起 app 与 Nginx 并冒烟测试。

**日常发布**：本地 `git push` → 服务器 `git pull` → `SKIP_BUILD=1 bash scripts/deploy.sh`
（`SKIP_BUILD=1` 表示复用已加载的镜像；改了应用代码则先用
`docker save` + `scp` + `docker load` 传新镜像，见下方"镜像分发"）

**镜像分发（服务器拉不了 Docker Hub 时）**：

```bash
# 本地：构建并导出
docker compose --env-file .env.prod -f docker-compose.prod.yml build app
docker save shortlink-app:latest -o shortlink-app.tar
scp shortlink-app.tar shortlink-server:~/
# 服务器：加载
docker load -i ~/shortlink-app.tar
```

## API

| 接口 | 说明 |
|---|---|
| `GET /` | 服务首页（接口说明 + 示例，给人看的，不进 OpenAPI） |
| `POST /api/shorten` | 长链换短码，返回 `{code, short_url, long_url}` |
| `GET /{code}` | 短码 302 跳转 + 进程内计数（后台每 5s 批量落库） |
| `GET /api/stats/{code}` | 单链访问统计（读 `url_stat` 聚合表，含 5s 级延迟） |
| `GET /health` | 健康检查（供容器探针用） |
| `GET /metrics` | Prometheus 抓取端点（**公网拒绝**，仅容器网络内可达） |

## 可观测性

`deploy.sh` 默认连监控栈一起起（`WITH_MONITORING=0` 可关）：

- **Prometheus**（不映射端口）：15s 抓取 `/metrics`，保留 7 天
- **Grafana**（仅 `127.0.0.1:3000`）：7 个面板——QPS / 延迟分位 / 缓存分层 /
  回源与穿透 / 熔断状态 / 统计积压 / 命中率
- **告警** 7 条，每条带 runbook（见 `deploy/alerts.yml`）

```bash
# 看看板（Grafana 不暴露公网，走 SSH 隧道）
ssh -L 3000:localhost:3000 shortlink-server   # 然后浏览器开 http://localhost:3000

# 直接查指标
docker compose -f docker-compose.prod.yml exec prometheus \
  wget -qO- 'http://127.0.0.1:9090/api/v1/query?query=up'
```

日志是单行 JSON（`APP_ENV=prod`），带 `request_id` 与 `client_ip`：

```bash
docker logs shortlink-prod-app --tail 100 | grep '"level": "ERROR"'
# 按 request_id 串起一次请求的全链路（客户端报障时用这个）
docker logs shortlink-prod-app --tail 1000 | grep 'a1b2c3d4e5f6a7b8'
```
| `GET /internal/cache-stats` | 缓存命中率 / 回源次数 / 熔断状态 / 过滤器拒绝数（单进程视图，主口径见 `/metrics`） |

## 设计决策记录（为什么这么选）

<!-- 每做一个选型，就往这里补一条：问题 → 备选方案 → 选择理由。面试官最爱问这个。 -->

| # | 决策 | 理由 |
|---|---|---|
| 1 | 短码生成：号段式自增 ID + Base62 | 发号器不依赖数据库自增锁；全局唯一且递增，利于 InnoDB 聚簇索引顺序写入 |
| 2 | ORM：SQLAlchemy 2.0 async + Alembic | 迁移先行，避免 Week 3 被表结构变更卡住 |
| 3 | 依赖管理：uv | 比 pip 快一个数量级，锁文件保证可复现 |
| 4 | 部署形态：Docker Compose | Week 1-2 的目标是"一键起来"，不做 K8s 过度设计 |
| 5 | 镜像分层：多阶段构建（uv 装依赖 → 干净运行时） | 运行镜像不带编译器与缓存，体积更小、攻击面更小；依赖层独立缓存，改源码不重装依赖 |
| 6 | 容器非 root（uid 10001） | 容器逃逸时的第一道防线，也是常见安全审计项 |
| 7 | 只暴露 Nginx 80，MySQL/Redis/app 全在内部网络 | 数据库端口永不暴露公网；本地开发才需要直连 3306 |
| 8 | 迁移不进容器启动流程，由部署脚本显式执行 | 启动与 schema 变更解耦；回滚时不会出现"代码退回但表已改" |
| 9 | Nginx 不开缓存 | 缓存策略属于应用层（Week 3），两处都缓存会让"缓存命中率"指标失去意义 |
| 10 | 短码列用 `utf8mb4_bin` | Base62 区分大小写，库默认 `utf8mb4_unicode_ci` 会让 `w` 与 `W` 撞主键、且跳转命中错误记录 |
| 11 | 穿透用**水位守卫**而非布隆过滤器 | 短码是 Base62(自增 ID)，ID > 已分配 max_id 就一定不存在：O(1) 内存、零假阴性、不用预热。布隆的优势（任意键空间）在这里用不上，代价却全在 |
| 12 | 击穿用**逻辑过期**而非互斥锁 | 短链不可变，旧值不会错只会旧。实测过期瞬间 P99 19ms vs 互斥锁 82ms vs 无保护 116ms。**前提是数据不可变**，加"修改 URL"接口就必须换回互斥锁 |
| 13 | 雪崩：TTL 抖动 + 熔断降级 | 抖动只挡"集体过期"，挡不住"Redis 挂掉"；后者靠熔断把每请求一次超时摊成每冷却期一次探测 |
| 14 | Redis 是加速器不是数据源 | 所有 Redis 操作吞异常 + 降级查库；前置过滤器故障时必须**放行**（误杀真实链接比多查一次库严重得多） |
| 15 | 写入路径主动覆盖负缓存 | 短码可预测，攻击者能提前把 404 预埋到未生成的号上；新建链接必须覆盖而非等自然过期 |
| 16 | uvloop 只做开关不预设结论 | 实测 QPS 无提升、P99 从 82ms 降到 46ms（两轮复现）；只报 QPS 会得出错误结论 |
| 17 | 多级缓存：L1 只存正结果 | 负缓存进各 worker 的进程内存无法跨进程失效，新建链接会被别的 worker 判 404——正确性事故；Redis 层负缓存共享无此问题 |
| 18 | store() 只预热 L2，不预热 L1 | 预热 L1 会短路逻辑过期的 stale 检测（测试抓出的回归）：旧值在 L1 TTL 内一直"合法"，后台刷新轮不到发生 |
| 19 | 跳转路径惰性开 session | py-spy 火焰图显示 Session.__init__ 占热路径 ~7%，但 >96% 请求被 L1/L2 挡住用不到 session；依赖注入惯用法给热路径让路 |
| 20 | 连接池 10+20 → 20+40 | L1 上线后回源变成突发，100 并发冷启动 miss 打穿 30 连接上限；MySQL max_connections=151，单 worker 60 连接占 40%。这是"L1 → 突发 → 池耗尽 → 调大"全链路的最后一环 |
| 21 | 统计走内存聚合 + 批量 upsert，不用消息队列 | 每请求投递消息只是把瓶颈从 MySQL 挪到 Redis（仍是每请求一次 IO）。实测：同步 UPDATE 1250 QPS → Redis RPUSH 4345 → 内存聚合 70 万，**差 560 倍**。核心是减少 IO 次数，不是换个地方做 IO |
| 22 | 统计用聚合表而非明细流水 | 十万 QPS 的明细就是十万行/秒随机写；99% 明细没人看。"最近访问明细"需求由 Week 7 的结构化日志承载，不该用 OLTP 表重复实现 |
| 23 | 跳转用 302 不用 301 | 301 被浏览器永久缓存，第二次访问起不再回来，统计从第二次起全丢。短链要统计就必须 302 |
| 24 | XFF 从右往左扫取第一个非内网 IP | XFF 最左值客户端可伪造（Nginx 只在末尾追加）。取第一个是教科书级错误；从右扫才能拿到我们自己的代理链追加的可信值 |
| 25 | Celery 之外还要进程内调度器 | Celery worker 与 uvicorn 是不同进程，内存缓冲不共享。Web 进程攒的计数必须自己 flush，Celery 只负责清理与二次保险 |
| 26 | 指标用 Histogram 而非 Summary | Summary 在每进程内算分位，多 worker 无法合并（各算各的 P99）；Histogram 的桶可跨实例求和，Prometheus 侧才算得出真 P99 |
| 27 | 指标标签只用有界维度 | `code` 当标签会产生 62^7 量级的时间序列（cardinality explosion），Prometheus 内存直接爆；`route` 用模板 `/{code}` |
| 28 | request_id 走 ContextVar 而非参数 | 第三方库（SQLAlchemy/redis）传不进参数；ContextVar 按协程隔离，并发请求不串 ID；上游有 ID 就复用，并回传响应头 |
| 29 | Grafana 只绑回环、Prometheus 不映射端口 | 一个人用的面板不值得维护第二套认证与 TLS；2C 机器资源花在服务上。看板走 SSH 隧道 |
| 30 | 告警只报结果不报原因 | 不报 CPU（报错误率/延迟），因为 CPU 高的后果必然是那些指标。低命中率告警带流量条件，避免冷启动误报 |

## 部署踩坑记录（都是真实事故，面试可直接讲）

| 现象 | 根因 | 修法 |
|---|---|---|
| 容器起来后所有写接口 500，日志只有 `'cryptography' package is required` | `aiomysql` 0.3 把 extra 从 `cryptography` 改名为 `rsa`，写 `aiomysql[cryptography]` 会**静默失效**；本地 venv 残留旧包掩盖了问题 | 在真正的驱动上声明 `pymysql[rsa]`，并让 `uv.lock` 显式包含 `cryptography` |
| 并发压测下大量 `Duplicate entry` / 500 | `code` 列沿用库默认 `utf8mb4_unicode_ci`，大小写不敏感；Base62 里 `1012w` 与 `1012W` 是两个不同短码，却撞同一个主键 | 迁移把列改成 `utf8mb4_bin`；模型用 `with_variant` 只在 MySQL 生效（SQLite 测试替身不认识该排序规则） |
| 读路径可能跳到别人的链接 | 同上：`WHERE code = '1012w'` 会命中 `1012W` 的记录 | 同上，改用二进制比较 |
| 500 时日志里什么都查不到 | 写库的 `except` 只 `raise HTTPException`，异常被吞掉 | 改 `logger.exception` 记录 code 与 url |
| 新库上第一次 `POST /api/shorten` 必 500 | `segment_alloc` 只建表、从不插初始号段；本地靠手工 INSERT 掩盖 | 加迁移 `b7f3a91c2d40` 初始化号段行，纳入 `upgrade head` |
| 构建卡在 `docker/dockerfile:1` 十几分钟 0B | Dockerfile 首行 `# syntax=` 指令强制从 Docker Hub 拉构建前端，服务器只配了镜像加速 | 删掉该指令，用内置解析器 |

## 压测数据表

> 本机实测（16 核 / 7.5G WSL2，MySQL 8.4 + Redis 7.4 在 Docker 内），
> **不是**云服务器数据。完整分析与复现命令见 [docs/cache.md](docs/cache.md)（Week 3-4）
> 与 [docs/bench.md](docs/bench.md)（Week 5，Locust 端到端 + py-spy）。

### Week 5：Locust 端到端（100 并发 / Zipf 热点分布 / 30s 每档）

| 优化步骤 | QPS | P50 (ms) | P99 (ms) | 失败 | 配置 |
|---|---|---|---|---|---|
| 基线（无缓存） | 501 | 80 | 770 | 0 | 池 10+20 |
| + Redis Cache Aside（逻辑过期） | 998 | 56 | 140 | 0 | 池 10+20 |
| + 进程内 L1 LRU | 1104 | 39 | 140 | 0 | 池 10+20 |
| + 惰性 session（py-spy 发现） | 455 | — | — | 220/14858 | 池 10+20 **打穿** |
| + 连接池 20+40 | **1449** | **26** | **88** | 0 | 全优化 |

因果链比表格更重要：**加 L1 → 回源变成突发 → 突发打穿连接池 → 池调大 → QPS 翻倍**。
L1 命中率 96.9%（34800/35877），Redis 挂掉时热点照常服务（降级不掉速）。

### Week 6：统计形态对照（100 并发 / 4000 次访问 / 50 个热点码）

| 统计形态 | QPS | P50 (ms) | 说明 |
|---|---|---|---|
| A. 同步写（每请求 UPDATE url_stat） | 1250 | 71 | 行锁争用 + 随机写 |
| B. Redis RPUSH（每请求一次往返） | 4345 | 11 | 只是把瓶颈从 MySQL 挪到 Redis |
| C. 内存聚合 + 批量 upsert（本项目） | **705105** | ~0 | 纳秒级 dict 自增，每 5s 批量落库 |

C 是纯计数上界。端到端（Locust，统计全开）：**1111 QPS / P50 41ms / 零失败**，
与 Week 5 关闭埋点同区间——统计不再是瓶颈。完整分析见 [docs/stats.md](docs/stats.md)。

### 进程内对照（100 并发，每轮 4000 请求，50 个热点短码）

| 优化步骤 | QPS | P50 (ms) | P99 (ms) | DB 回源 | 备注 |
|---|---|---|---|---|---|
| 基线（无缓存） | 1583 | 53.9 | 334 | 4000 | 每个请求都查库 |
| + Redis Cache Aside | 4003 | 13.4 | 299 | 99 | 命中率 97.5% |
| + 水位前置过滤 | 5831 | 13.9 | 113 | 100 | 尾延迟明显改善 |
| + 本地 L1 LRU | — | — | — | — | 见上表 Locust 端到端数据 |

### 击穿策略对比（100 并发打同一热点，1000 请求）

| 场景 | QPS | P99 (ms) | DB 回源 | 说明 |
|---|---|---|---|---|
| 冷启动 · 无保护 | 4193 | 120 | 100 | 全部并发回源 |
| 冷启动 · 互斥锁 | 4620 | 110 | **1** | 锁把回源压到 1 次 |
| 冷启动 · 逻辑过期 | 4302 | 122 | 100 | **退化**：没有旧值可返回 |
| 过期瞬间 · 无保护 | 4479 | 116 | 100 | |
| 过期瞬间 · 互斥锁 | 5357 | 82 | **1** | 其余请求排队或复用 |
| 过期瞬间 · 逻辑过期 | **6905** | **19** | **1** | 旧值立即返回，刷新后台做 |

### 穿透治理（2000 请求，20 个不存在的短码）

| 场景 | QPS | P99 (ms) | DB 回源 |
|---|---|---|---|
| 未来号 · 无防护 | 1331 | 161 | 2000 |
| 未来号 · 负缓存 | 5365 | 118 | 100 |
| 未来号 · 负缓存 + 水位过滤 | **34274** | **3.6** | **0** |
| 号段内空洞 · 无防护 | 1391 | 157 | 2000 |
| 号段内空洞 · 负缓存 | 4950 | 152 | 100 |
| 号段内空洞 · 负缓存 + 水位过滤 | 5431 | 125 | 100 |

两类必须分开看：过滤器对"未来号"直接拒（连 Redis 都不碰），
对"号段内空洞"完全无效——那只能靠负缓存。

### HTTP 层与 uvloop（真实 uvicorn + TCP，50 并发 × 8s）

| 场景 | QPS | P50 (ms) | P99 (ms) |
|---|---|---|---|
| asyncio + 无缓存 | 619 | 64.6 | 282 |
| asyncio + 逻辑过期 | 1278 | 34.3 | 82 |
| uvloop + 逻辑过期 | 1281 | 35.8 | **46** |
| asyncio + 互斥锁 | 1209 | 35.4 | 96 |
| uvloop + 互斥锁 | 1191 | 38.9 | **46** |

uvloop 提升的是尾延迟（P99 82→46ms，两轮复现），不是吞吐。
瓶颈在 Redis/MySQL 的 IO 等待而非事件循环，所以改善的是调度抖动。
Week 5 用 Locust 复测时无收益（1269 QPS / P99 100ms，噪声范围内）——
不同瓶颈形态下结论不同，"什么都没变"也是有效结论。

<!-- 这张表是简历上 "QPS xxxx" 那句话的唯一依据。没有数据不要写数字。 -->

### 复现

```bash
docker compose up -d && uv run alembic upgrade head
uv run python -m scripts.seed_bench --count 2000   # 压测数据准备
uv run python -m scripts.bench_cache               # 进程内：策略 × 三种异常
uv run python -m scripts.bench_http                # HTTP 层：uvloop / 策略对比
uv run python -m scripts.bench_stats               # 统计形态：同步 / Redis / 内存聚合

# Locust 端到端（正式基线，详细步骤见 docs/bench.md）：
CACHE_ENABLED=true CACHE_STRATEGY=logical_expire LOCAL_CACHE_MAXSIZE=10000 \
  DB_POOL_SIZE=20 DB_MAX_OVERFLOW=40 HITS_RECORD_ENABLED=false \
  PORT=8002 uv run python -m app.runtime &
SCENARIO=read_hot uv run locust -f scripts/locustfile.py --headless \
  -u 100 -r 20 -t 30s -H http://localhost:8002 --csv out

# py-spy 火焰图（压测进行中另开窗口）：
uv run py-spy record --pid <pid> --duration 15 --rate 100 --format speedscope -o profile.json
```

## 面试问答预演

<details>
<summary><b>为什么不用布隆过滤器防穿透？</b></summary>

短码是 Base62(自增 ID)，键空间严格单调——`ID > 已分配 max_id` 就一定不存在。
O(1) 内存（两个整数）、零假阴性、不用预热。布隆的优势（任意键空间）在这里
用不上，代价（预热、内存线性增长、重建）却全在。

但水位挡不住"号段内空洞"（号段已分配但号没发完），那只能靠负缓存——
两类必须分开测。实测：未来号用过滤后 34274 QPS / 零回源；
号段内空洞过滤后仍是 5431 QPS / 100 次回源。

</details>

<details>
<summary><b>逻辑过期 vs 互斥锁，你选哪个？</b></summary>

两种都实现了，压测对比：
- 过期瞬间：逻辑过期 **6905 QPS / P99 19ms**，互斥锁 5357 / 82ms
- 冷启动：逻辑过期**退化**（没有旧值可返回），互斥锁才有价值

选逻辑过期的前提是**数据不可变**（短链没有编辑接口）。
一旦加"修改 URL"，旧值就会"错"而不只是"旧"，必须换回互斥锁。

能说清"这个选择什么时候会失效"，比记住结论更有价值。

</details>

<details>
<summary><b>多级缓存的必要性？</b></summary>

两个维度都要答：
- **正常路径**：L1 命中率 96.9%，P50 从 56ms 降到 39ms（零网络往返）
- **故障路径**：Redis 挂掉时 L1 里的热点照常服务——**降级不掉速**

后者才是核心价值。单级缓存在故障场景没有任何缓冲。
设计约束：L1 只存正结果（负缓存无法跨进程失效，会误杀新链接）；
`store()` 只预热 L2（预热 L1 会短路逻辑过期的 stale 检测，这是测试抓出的回归）。

</details>

<details>
<summary><b>1449 QPS 是怎么来的？</b></summary>

一条完整的因果链，不是单点优化：
```
加 L1 → 回源从"稳定 4%"变成"突发 100 并发"
      → 连接池 10+20 被打穿（QueuePool timeout）
      → 池调到 20+40 → 1449 QPS / P99 88ms
```
中间还有一步：py-spy 发现 `Session.__init__` 占热路径 7%，
而 96% 请求用不到 session → 改惰性 session → 才暴露出池的突发容量不足。

**优化会移动瓶颈**，只看最后一步会得出"调池子就能翻倍"的错误结论。

</details>

<details>
<summary><b>统计为什么不直接用消息队列？</b></summary>

消息投递本身就是 IO。每请求投递一个消息，只是把瓶颈从 MySQL 挪到 Redis——
十万 QPS 就是两万次/秒的 Redis 写。

实测三种形态：同步 UPDATE 1250 QPS → Redis RPUSH 4345 → **内存聚合 70 万**。
差 560 倍。核心是**减少 IO 次数**，不是换个地方做 IO。

异步的代价要主动讲：落库失败回缓冲重试、kill -9 丢最近几秒、
优雅关闭靠 lifespan 顺序兜底（先刷缓冲再关连接池）。

</details>

<details>
<summary><b>XFF 应该取哪个 IP？</b></summary>

**不是第一个。** XFF 客户端可伪造，Nginx 的 `$proxy_add_x_forwarded_for`
在末尾追加。攻击者发 `X-Forwarded-For: 9.9.9.9`，到服务端变成
`9.9.9.9, 真实IP`——取第一个就拿到伪造值。

正确做法：从右往左扫，跳过内网段（10/8、172.16/12、192.168/16、回环），
第一个非内网 IP 才是我们自己的代理链追加的可信值。

这个方法成立的前提是"在 Nginx 反代后面"。绕过反代直连时它会失效——
能说清前提比背做法重要。

</details>

<details>
<summary><b>302 还是 301？</b></summary>

短链要统计就必须 302。301 会被浏览器**永久缓存**，第二次访问起不再请求
服务端，统计从第二次起全丢。

301 只适合"确定永不变更"的重定向（比如域名级 http→https）。

</details>

<details>
<summary><b>多 worker 下 P99 怎么算？</b></summary>

不能用 Summary——它在**每个进程内**算分位，多 worker 时无法合并
（worker A 的 P99 是 50ms、B 是 200ms，取平均没有意义）。

必须用 Histogram：桶是累加计数器，跨实例可直接求和，
Prometheus 侧 `histogram_quantile()` 才是真 P99。

另外标签只能用有界维度：`code` 当标签会产生 62^7 量级的时间序列
（cardinality explosion），所以 `route` 用模板 `/{code}`。

</details>

<details>
<summary><b>request_id 怎么在全链路传递？</b></summary>

用 `ContextVar` 而不是函数参数：从路由到 service 到 cache 到 DB 层，
参数传递会污染每一层签名，而且 **SQLAlchemy/redis 这些第三方库根本传不进去**。

ContextVar 是 asyncio 原生的上下文隔离机制，按协程隔离，并发请求不串 ID。
上游有 `X-Request-ID` 就复用（分布式追踪前提），并回传响应头
（用户报障时提供 ID，运维一把捞出全链路日志）。

</details>

## 项目结构

```
shortlink/
├── app/                          # 应用代码
│   ├── api/shortlink.py          #   两个核心接口：生成 + 302 跳转（只管 HTTP 形状）
│   ├── core/config.py            #   Pydantic Settings：缓存/连接池/守卫全部可配
│   ├── core/deps.py              #   依赖注入：engine / session / redis / idgen / service
│   ├── core/metrics.py           #   Prometheus 指标定义（Histogram + 有界标签）
│   ├── core/logging.py           #   JSON 日志 + request_id 中间件（ContextVar）
│   ├── models/url_map.py         #   短码主表（code 用 utf8mb4_bin）
│   ├── models/segment_alloc.py   #   号段分配表
│   ├── schemas/shortlink.py      #   请求/响应模型（Pydantic 校验）
│   ├── services/base62.py        #   Base62 编解码 + 格式校验
│   ├── services/idgen.py         #   号段式发号器（内存发号，耗尽才碰 DB）
│   ├── services/cache.py         #   Cache Aside + 互斥锁/逻辑过期 + 熔断降级
│   ├── services/local_lru.py     #   L1 进程内 LRU（TTL + 惰性过期 + 分层统计）
│   ├── services/hit_counter.py   #   访问计数聚合（内存 dict + 批量 upsert）
│   ├── services/stats_scheduler.py #  后台 flush 调度（含优雅关闭收尾）
│   ├── services/client_ip.py     #   XFF 从右往左扫取真实 IP
│   ├── services/prefilter.py     #   穿透前置过滤：水位守卫 + 布隆（对比实现）
│   ├── services/shortlink_service.py  # 三级过滤的编排
│   ├── tasks.py                  #   Celery 应用（flush / 清理任务）
│   ├── runtime.py                #   启动入口（BENCH_LOOP=asyncio|uvloop）
│   └── main.py                   #   入口；/health 必须注册在 /{code} 之前
├── alembic/
│   ├── env.py                    #   迁移环境（同步 pymysql 驱动）
│   └── versions/                 #   建表 → 号段种子 → 排序规则 → url_stat
├── scripts/bench_cache.py        #   进程内对照压测：策略 × 三种缓存异常
├── scripts/bench_http.py         #   HTTP 层压测：uvloop / 策略对比
├── scripts/bench_stats.py        #   三种统计形态对照（同步/Redis/内存聚合）
├── scripts/locustfile.py         #   Locust 压测（Zipf 热点分布、多场景）
├── scripts/seed_bench.py         #   压测数据准备（可复现的热点结构）
├── tests/                        # 168 个测试，覆盖率 91%（CI 门槛 80%）
├── deploy/nginx.conf             # 反代、gzip、XFF 透传、keepalive、/metrics 拒绝公网
├── deploy/prometheus.yml         # 抓取配置（15s 间隔，7 天保留）
├── deploy/alerts.yml             # 7 条告警规则（每条带 runbook）
├── deploy/grafana/               # 数据源/看板 provisioning + 7 面板看板 JSON
├── scripts/deploy.sh             # 服务器幂等部署（支持 SKIP_BUILD=1 / WITH_MONITORING=0）
├── Dockerfile                    # 多阶段构建，非 root uid 10001，内置 HEALTHCHECK
├── docker-compose.yml            # 本地开发：MySQL + Redis（映射 3306/6379）
├── docker-compose.prod.yml       # 生产：app + worker + beat + MySQL + Redis + Nginx
├── .env.example                  # 本地开发环境变量模板
├── .env.prod.example             # 生产环境变量模板（真 .env.prod 不提交）
├── .dockerignore                 # 构建上下文排除项
├── .github/workflows/ci.yml      # CI 四道门：lint/类型/覆盖率 + 配置校验 + 镜像构建
├── docs/design.md                # 设计文档 + 决策记录 + 面试问答预演
├── docs/cache.md                 # 缓存层技术笔记（三种异常 + 实测数据）
├── docs/bench.md                 # 压测与优化笔记（Locust + py-spy + 连接池）
├── docs/stats.md                 # 异步统计笔记（批量聚合 + XFF + 302）
├── docs/observability.md         # 可观测性笔记（Histogram vs Summary / 告警设计）
├── docs/article.md               # 对外技术文章（四次优化与四个事故）
├── docs/weekly/                  # 每周周报（含卡点与面试素材）
└── pyproject.toml                # 依赖、ruff/black/mypy/pytest/coverage 配置
```

## 本地环境备忘

- WSL Ubuntu 24.04 内运行 Docker Engine（虚拟磁盘在 E 盘，不占 C 盘）
- uv 已配置清华 PyPI 镜像、缓存目录 `D:\uv\cache`
- 云服务器：阿里云轻量 2C1.6G/2G swap，Ubuntu 24.04，公网 `101.200.80.105`
  - SSH 端口 10022，密钥登录，ufw 只放行 10022/80/443
  - Docker 配了镜像加速（`docker.1ms.run` + daocloud），**直连 Docker Hub 不通**
  - 代码目录 `~/shortlink`，从 GitHub clone，更新走 `git pull`
