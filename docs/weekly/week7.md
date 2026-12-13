## Week 7 (2026-12-13)

- **计划完成**：Prometheus + Grafana、结构化日志（JSON + request_id）、
  告警规则、Nginx 配置补全、生产部署更新
- **实际完成**：全部完成，且在本机用真实 Prometheus 实例验证了抓取链路
  （up=1、P99 查询返回 9ms、命中率 100%），7 条告警规则通过 promtool 校验
- **卡住的地方**：没有硬卡点。两处需要注意的地方记在下面
- **下周调整**：Week 8 的 CI 需要加 `/metrics` 端点的冒烟检查；
  另外 promtool 校验应该进 CI（规则写错了只在告警触发时才发现，太晚）
- **学到的关键认知（一句话）**：
  **可观测性的难点不在"装工具"，而在"多进程下的口径统一"。**
  Summary 在多 worker 下算不出整体 P99（各算各的无法合并），必须用 Histogram；
  进程内计数在运维视角永远是"某个 worker 的局部真相"，
  必须让 Prometheus 按 instance 采集再聚合。
  第二个认知：**告警要报结果不要报原因**——不报 CPU 高，报错误率与延迟，
  因为前者的后果必然是后者，多一条只会制造告警疲劳。

## 本周产出清单

| 产出 | 位置 |
|---|---|
| Prometheus 指标定义（Histogram + 有界标签） | `app/core/metrics.py` |
| JSON 日志 + request_id 中间件 | `app/core/logging.py` |
| `/metrics` 端点 + 中间件注册 | `app/main.py` |
| 缓存/过滤/统计全链路指标接入 | `app/services/cache.py`、`prefilter.py`、`stats_scheduler.py` |
| Prometheus 抓取配置 | `deploy/prometheus.yml` |
| 7 条告警规则（每条带 runbook） | `deploy/alerts.yml` |
| Grafana 数据源/看板 provisioning | `deploy/grafana/provisioning/` |
| 7 面板看板 | `deploy/grafana/dashboards/shortlink-overview.json` |
| 生产编排加 prometheus + grafana | `docker-compose.prod.yml` |
| 部署脚本加监控栈与冒烟 | `scripts/deploy.sh` |
| 技术笔记 | `docs/observability.md` |
| 测试：140 → 157 个 | `tests/test_observability.py` |

## 两个设计决策（面试素材）

### 1. Histogram 而不是 Summary

这是本周最容易做错的点，也是最值得讲的：

| | Summary | Histogram |
|---|---|---|
| 分位数在哪算 | 每进程内 | Prometheus 侧 |
| 多 worker 能否合并 | **不能**（各算各的 P99，平均无意义） | 桶可跨实例求和 |

生产是 2 个 worker。用 Summary 的话，Prometheus 看到的是两个独立的分位数，
**算不出整体 P99**。Histogram 的桶是分布本身，求和后 `histogram_quantile()`
才是真 P99。这是"用过这个工具"和"理解它为什么必须这么用"的区别。

### 2. 标签的高基数陷阱

`code` 绝不能当标签——短码空间 62^7 ≈ 3.5 万亿，每个值一个时间序列，
Prometheus 内存直接爆。所以 `route` 用路由模板 `/{code}`
（`request.scope["route"].path`），不是实际路径。

## 本机实测验证

不是"配好了没跑"，是真的起了 Prometheus 抓：

```
up{job="shortlink-app"} = 1                    # 抓取正常
lastScrapeDuration = 2.83ms                    # 抓取开销可忽略
histogram_quantile(0.99, ...) = 0.009          # 跳转 P99 = 9ms
sum(rate(hit)) / sum(rate(total)) = 1.0        # 命中率 100%（L1）
```

告警规则：`promtool check rules` → **SUCCESS: 7 rules found**。

日志实测（JSON 单行）：

```json
{"ts": "2026-12-13T17:57:36.946", "level": "INFO", "logger": "app.access",
 "msg": "request", "request_id": "5b07ef36532e469c", "client_ip": "203.0.113.88",
 "method": "GET", "path": "/10252", "status": 302, "duration_ms": 0.83,
 "route": "/{code}"}
```

`request_id` 从上游 `X-Request-ID` 复用并回传响应头，已用 curl 验证。

## 面试素材（本周新增四个故事）

1. **"多 worker 下 P99 怎么算"** —— Summary 无法跨进程合并，必须 Histogram。
   能讲清"为什么必须这么用"比背工具名有价值。
2. **"request_id 怎么全链路传递"** —— ContextVar 而非参数（第三方库传不进）；
   上游复用、响应头回传（用户报障能一把捞出）。
3. **"告警怎么避免疲劳"** —— 只报结果不报原因；低命中率带流量条件；
   每条带 runbook。
4. **"为什么 Grafana 不暴露公网"** —— 一个人用的面板不值得维护第二套认证与 TLS；
   SSH 隧道足够。资源花在服务上。

## 下周预告（Week 8：收尾与传播）

- README 终稿（架构图 + 设计决策 + 压测数据，陌生人能一键启动）
- 单测覆盖率补齐（核心模块 80%+）
- GitHub Actions 加 promtool 校验与 /metrics 冒烟
- 技术文章（把三个月的四个真实故障写成可传播的内容）
