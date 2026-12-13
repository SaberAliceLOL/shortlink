"""Celery 应用与任务（Week 6）。

## 为什么统计要离开请求路径

跳转接口的职责是"尽快把 302 发出去"。统计是**旁路信息**：
晚 5 秒落库没人受影响，但它如果拖慢跳转，所有用户都受影响。
所以统计必须异步——Web 进程只做一次内存累加（纳秒级），
真正写库交给独立的 worker 进程。

## 为什么还留着"进程内聚合"

有人会问：既然有 Celery，为什么不每个请求投一个消息？
因为消息投递本身就是 IO（Redis 往返 ~0.2ms）。十万 QPS 就是两万次/秒的
Redis 写——这跟直接写 MySQL 的差别只是把瓶颈从 MySQL 挪到 Redis。
**先内存聚合再批量投递**，投递频率从"每请求"降到"每 flush 周期"。

## 两种触发方式

1. **定时 beat**（默认 5s）：不管有没有数据，每 5 秒 flush 一次。
   优点是简单、延迟可预期；缺点是空跑。
2. **阈值触发**：缓冲键数超过阈值时立刻投递。优点是大流量下延迟更低。
   两者并存：定时任务兜底，阈值触发应对突发。
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Coroutine
from datetime import datetime, timedelta
from typing import Any

from celery import Celery
from celery.schedules import schedule

from app.core.config import get_settings

logger = logging.getLogger(__name__)

settings = get_settings()

# broker 与 backend 都复用同一个 Redis：统计任务不需要结果回传，
# 但保留 backend 便于排查（AsyncResult.state）。
celery_app = Celery(
    "shortlink",
    broker=settings.redis_url,
    backend=settings.redis_url,
)

celery_app.conf.update(
    task_serializer="json",
    result_serializer="json",
    accept_content=["json"],
    timezone="Asia/Shanghai",
    enable_utc=True,
    # 任务执行硬超时：单个 flush 任务超过 30s 说明 DB 有问题，
    # 杀掉比堆积好——积压的 flush 只会让恢复更慢。
    task_time_limit=30,
    task_soft_time_limit=20,
    # 一次最多预取 1 个任务：flush 是"批量写"，预取多个不会更快，
    # 只会让故障时丢更多未确认的任务。
    worker_prefetch_multiplier=1,
    # 任务不重试：flush 失败的数据在进程内缓冲里（restore 过了），
    # beat 下一轮会再写。让 Celery 重试同一批反而会重复计数。
    task_acks_late=True,
)

# 定时 flush：每 5 秒一次。这个间隔是"统计延迟"与"DB 压力"的折中。
# 5s × 峰值 QPS 决定单批大小——5000 QPS 下每批约 2.5 万次访问，
# 聚合后通常只有几百个不同短码，一条 SQL 写完。
celery_app.conf.beat_schedule = {
    "flush-hit-stats": {
        "task": "app.tasks.flush_hit_stats",
        "schedule": schedule(run_every=settings.stats_flush_interval_seconds),
    },
    "cleanup-expired-stats": {
        "task": "app.tasks.cleanup_stale_stats",
        "schedule": schedule(run_every=settings.stats_cleanup_interval_seconds),
    },
}


def _run_async[T](coro: Coroutine[Any, Any, T]) -> T:
    """在 Celery 的同步 worker 里跑协程。

    每个任务新建一个事件循环：Celery worker 进程是同步模型，
    没有现成的 loop。代价是每次建/销毁 loop（微秒级），
    对"每 5 秒一次"的任务完全可以接受。
    """
    return asyncio.run(coro)


@celery_app.task(name="app.tasks.flush_hit_stats")  # type: ignore[untyped-decorator]
def flush_hit_stats() -> dict[str, int]:
    """把 Web 进程缓冲里的访问计数批量写进 url_stat。

    注意：Web 进程与 Celery worker 是**不同进程**，内存不共享。
    所以真实部署里，Web 进程自己也要按时间/阈值触发 flush
    （见 app/services/stats_scheduler.py），Celery 任务是
    "额外一道保险 + 处理 worker 自己收到的数据"。
    这个任务在 worker 进程里通常没有缓冲可写（返回 0），
    它的主要价值是：如果 Web 进程也跑了 Celery 的 beat 调度，
    能确保至少有人定期检查并落库。
    """
    from app.core.deps import hit_writer

    written = _run_async(hit_writer.flush())
    if written:
        logger.info("Celery flush 落库 %d 个短码", written)
    return {"codes": written}


@celery_app.task(name="app.tasks.cleanup_stale_stats")  # type: ignore[untyped-decorator]
def cleanup_stale_stats() -> dict[str, int]:
    """清理过期统计（Week 6 的"定时任务 + TTL 双保险"里的定时任务那半）。

    两类清理：
      1. url_map 里已过期的短码（如果配了 TTL）→ 级联删 url_stat
      2. url_stat 里长期无访问的孤儿行 → 删掉，防止表无限增长

    这里先实现第 2 类（孤儿统计），第 1 类要等 Week 7 加过期字段。
    """
    from app.core.deps import AsyncSessionLocal

    async def _cleanup() -> int:
        from sqlalchemy import text

        async with AsyncSessionLocal() as session:
            # 时间边界在 Python 侧算好再传参：`INTERVAL :days DAY` 这种写法
            # 里的 `:days` 是**标识符位置**而不是值位置，MySQL 不接受参数绑定，
            # SQLite 也根本没有 INTERVAL 类型。算好时间点再传，两种方言都成立。
            cutoff = datetime.now() - timedelta(days=settings.stats_retention_days)
            result = await session.execute(
                text("DELETE FROM url_stat WHERE last_hit_at < :cutoff"),
                {"cutoff": cutoff},
            )
            await session.commit()
            return int(result.rowcount or 0)  # type: ignore[attr-defined]

    deleted = _run_async(_cleanup())
    if deleted:
        logger.info("清理了 %d 行过期统计", deleted)
    return {"deleted": deleted}
