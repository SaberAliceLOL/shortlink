"""进程内统计 flush 调度器（Week 6）。

## 为什么 Web 进程需要自己的调度器

Celery worker 与 uvicorn 是**不同进程**，内存里的 `LocalCounter` 不共享。
Web 进程攒的计数必须由它自己落库；Celery beat 只能触发 worker 进程里的任务，
对 Web 进程的缓冲一无所知。所以：

  Web 进程   → 自己的 asyncio 后台任务，按时间/阈值 flush（本模块）
  Celery     → 独立的清理任务 + 可选的二次保险

这是"进程内缓冲"这个设计必然带来的分工，不是多余的重复。

## 为什么不用 Celery 投递"每个请求"

见 app/tasks.py 的说明：消息投递是 IO，十万 QPS 会把 Redis 打成瓶颈。
进程内聚合 + 定期 flush 才是对的粒度。

## 生命周期

由 FastAPI 的 lifespan 启动与取消。取消时做最后一次 flush——
优雅关闭不丢计数，这比"少写几行日志"重要。
"""

from __future__ import annotations

import asyncio
import logging
from contextlib import suppress

from app.core.metrics import STATS_FLUSH_FAILURES, STATS_FLUSHES, STATS_PENDING_CODES
from app.services.hit_counter import BatchWriter

logger = logging.getLogger(__name__)


class StatsFlusher:
    """后台循环：定期把 LocalCounter 的缓冲写进 url_stat。

    单飞：同一时刻只有一个 flush 在跑（用 asyncio.Lock）。
    没有单飞时，定时触发与阈值触发可能并发 flush，导致同一批数据被写两次。
    """

    def __init__(
        self,
        writer: BatchWriter,
        *,
        interval_seconds: float = 5.0,
    ) -> None:
        self._writer = writer
        self._interval = interval_seconds
        self._task: asyncio.Task[None] | None = None
        self._stop = asyncio.Event()
        self._lock = asyncio.Lock()
        self.flushes = 0
        self.total_written = 0

    def start(self) -> None:
        if self._task is not None:
            return
        self._stop.clear()
        self._task = asyncio.create_task(self._loop(), name="stats-flusher")

    async def stop(self) -> None:
        """停止循环并做最后一次 flush（优雅关闭不丢计数）。"""
        if self._task is None:
            return
        self._stop.set()
        try:
            await asyncio.wait_for(self._task, timeout=5.0)
        except (TimeoutError, asyncio.CancelledError):
            self._task.cancel()
            # 取消后等它真正退出：吞掉一切（含 CancelledError），
            # 因为这里已经在关闭路径上，任何异常都不该阻止最后的 flush。
            with suppress(BaseException):
                await self._task
        self._task = None
        await self.flush_once()  # 收尾

    async def flush_once(self) -> int:
        """执行一次 flush。并发安全（单飞）。返回写入的短码数。

        这里的异常语义：`BatchWriter.flush` 自己已经吞掉落库异常并返回 0，
        所以正常情况下这里不该抛。但**关闭路径上的收尾 flush 必须有兜底**——
        DB 已不可用时抛出去会让 lifespan 的后续清理（engine.dispose、
        redis.aclose）全部跳过，连接泄漏比丢几秒计数严重得多。
        """
        try:
            async with self._lock:
                written = await self._writer.flush()
                if written:
                    self.flushes += 1
                    self.total_written += written
                    STATS_FLUSHES.inc()
                elif self._writer.last_error is not None:
                    STATS_FLUSH_FAILURES.inc()
                # 缓冲积压量：持续升高 = flush 跟不上（DB 可能有问题）
                STATS_PENDING_CODES.set(self._writer.counter.pending_codes)
                return written
        except Exception:  # noqa: BLE001 — 后台路径，绝不能让统计影响主流程
            STATS_FLUSH_FAILURES.inc()
            logger.exception("统计 flush 异常（数据仍在缓冲，下轮重试）")
            return 0

    async def _loop(self) -> None:
        while not self._stop.is_set():
            # 用 wait_for 而不是 sleep：stop 事件能立刻打断等待，
            # 否则关闭时最多要等一个完整 interval（5s），拖慢发布。
            with suppress(TimeoutError):
                await asyncio.wait_for(self._stop.wait(), timeout=self._interval)
            if self._stop.is_set():
                break
            try:
                await self.flush_once()
            except Exception:  # noqa: BLE001 — 后台任务绝不能把异常漏给事件循环
                logger.exception("统计 flush 失败，等待下一轮")
