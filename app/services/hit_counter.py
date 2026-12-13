"""访问计数聚合器：把 N 次随机写压缩成 1 次批量写（Week 6 的核心优化）。

## 要解决的问题

跳转路径上是**读多写多**的形态。如果每个请求都 `UPDATE url_stat SET hit_count = hit_count + 1`，
十万 QPS 就是十万次行锁争用 + 十万次随机写。热点短码的同一行会被锁成串行，
DB 立刻成为瓶颈——这正是"同步写 vs 异步批写"要对比的实验。

## 怎么解决

两级聚合，两层都用"攒一批再写"的思路：

1. **进程内聚合**（`LocalCounter`）：先用 dict 累加，纯内存操作，纳秒级。
2. **批量落库**（`flush()`）：把 dict 里的 `code -> delta` 用一条
   `INSERT ... ON DUPLICATE KEY UPDATE hit_count = hit_count + VALUES(hit_count)`
   批量写完。一个 batch 里 N 个短码 = 1 条 SQL。

   200 次访问 1 个热点码 → 1 次内存累加 + 1 条 SQL 更新 +1 次数。
   200 次访问 200 个不同码 → 1 条 SQL（VALUES 有 200 行）。

## 为什么不用 Redis 计数器做中间层

Redis `INCR` 确实是原子的，但它是**一次网络往返**——聚合的意义是省 IO。
进程内 dict 比 Redis 再快一个数量级，而且少了"Redis 挂了怎么办"的问题。
代价是多 worker 各自计数：这没问题，因为写入是 `hit_count + delta`
原子累加，多个 worker 的 delta 叠加是正确结果（不是覆盖）。

## 幂等与丢数据的取舍

`flush()` 失败时**不清空**缓冲区，下次重试。宁可多算（重复 flush 同一批）
也不漏算——但重复 flush 会多算，所以 flush 成功后必须立刻清空出这批。
真实丢失窗口：进程被 kill -9 时缓冲区里未 flush 的计数会丢。
这个取舍是明确的：统计精度换跳转延迟，且丢的只是"最近几秒的计数"。
"""

from __future__ import annotations

import logging

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

logger = logging.getLogger(__name__)

# 批量落库的 SQL：MySQL 的 upsert 语法。
# 用 hit_count = hit_count + VALUES(hit_count) 而不是直接覆盖，
# 保证多 worker 并发聚合时计数是累加的，不会互相覆盖。
_UPSERT_SQL = """
INSERT INTO url_stat (code, hit_count, last_hit_at, updated_at)
VALUES (:code, :delta, NOW(), NOW())
ON DUPLICATE KEY UPDATE
    hit_count = hit_count + VALUES(hit_count),
    last_hit_at = VALUES(last_hit_at),
    updated_at = NOW()
"""

# SQLite 替身（单测用）没有 ON DUPLICATE KEY UPDATE，用两种方言分开。
# 这跟 url_map 的 collation 是同一类问题：生产方言与测试方言必须分开写。
_UPSERT_SQL_SQLITE = """
INSERT INTO url_stat (code, hit_count, last_hit_at, updated_at)
VALUES (:code, :delta, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)
ON CONFLICT(code) DO UPDATE SET
    hit_count = hit_count + excluded.hit_count,
    last_hit_at = excluded.last_hit_at,
    updated_at = CURRENT_TIMESTAMP
"""


class LocalCounter:
    """进程内计数器：先把访问聚合成 `code -> delta`，再交给 flush 批量落库。

    它不是线程安全的，也不需要：uvicorn 单 worker 是单事件循环，
    所有调用都在同一个线程里。多 worker 靠"每个 worker 一份 + 数据库原子累加"保证正确。
    """

    def __init__(
        self,
        *,
        max_codes: int = 10_000,
        flush_threshold: int = 1_000,
    ) -> None:
        self._counts: dict[str, int] = {}
        self._max_codes = max_codes
        self._flush_threshold = flush_threshold
        self.overflowed = False  # 是否曾因键数触顶而被要求提前落库
        self.flushed_batches = 0

    def incr(self, code: str) -> None:
        """记一次访问。纯内存，不碰 IO。"""
        self._counts[code] = self._counts.get(code, 0) + 1
        # 键数触顶时置位，由定时任务尽快 flush。为什么不在这里直接 await 落库：
        # incr 在跳转热路径上，绝不能因为"缓冲区满了"而阻塞请求。
        # 上界存在的意义是防内存爆掉，不是保证实时落库。
        # 这个上界是敌人可控的（攻击者可以逐个访问不同短码），所以必须有。
        if len(self._counts) >= self._max_codes:
            self.overflowed = True

    @property
    def pending_codes(self) -> int:
        return len(self._counts)

    @property
    def should_flush(self) -> bool:
        """攒够了就该落库。调用方（定时任务）也可以按时间无条件 flush。"""
        return self.overflowed or len(self._counts) >= self._flush_threshold

    def snapshot(self) -> dict[str, int]:
        """取走当前缓冲（并清空）。返回的是"这批要写的 delta"。

        为什么取走而不是复制：flush 成功后这批就不该再被写第二遍，
        否则会重复计数。失败时调用方负责把数据还回来（见 BatchWriter）。
        """
        batch = self._counts
        self._counts = {}
        return batch

    def restore(self, batch: dict[str, int]) -> None:
        """flush 失败时把这批数据还回缓冲，与后来新的增量合并。"""
        for code, delta in batch.items():
            self._counts[code] = self._counts.get(code, 0) + delta


class BatchWriter:
    """把 LocalCounter 的缓冲批量写进 url_stat。

    单进程内的实例是全局单例（deps 里装配），定时任务调 flush()。
    flush 的语义是"尽力而为"：成功就清空，失败就把数据还回缓冲等下一轮。
    """

    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        counter: LocalCounter | None = None,
        *,
        is_sqlite: bool = False,
    ) -> None:
        # 直接持有 sessionmaker（它本身是"调用即得 session"的可调用对象）。
        # 用 sessionmaker 而不是 engine，是因为写入需要 transaction 边界，session 负责这件事。
        self._factory = session_factory
        self.counter = counter or LocalCounter()
        # 方言由调用方显式声明，而不是从 sessionmaker 内部反射——
        # SQLAlchemy 的 sessionmaker 没有稳定的公开方式反查 bind 的方言名，
        # 靠 `_factory.kw.get("bind")` 这类内部结构会在版本升级时静默失效。
        self._sql = _UPSERT_SQL_SQLITE if is_sqlite else _UPSERT_SQL
        self.last_batch_size = 0
        self.last_error: str | None = None

    async def flush(self) -> int:
        """落库一次。返回写入的短码数量；无数据返回 0。"""
        if not self.counter._counts:
            return 0
        batch = self.counter.snapshot()
        if not batch:
            return 0
        params = [{"code": code, "delta": delta} for code, delta in batch.items()]
        try:
            async with self._factory() as session:
                from sqlalchemy import text

                await session.execute(text(self._sql), params)
                await session.commit()
        except Exception as e:  # noqa: BLE001 — 统计失败不能影响跳转，只能还回数据重试
            self.counter.restore(batch)
            self.last_error = f"{type(e).__name__}: {e}"
            logger.warning("访问统计落库失败，%d 个短码的计数已还回缓冲", len(batch))
            return 0
        self.counter.flushed_batches += 1
        self.last_batch_size = len(batch)
        self.last_error = None
        self.counter.overflowed = False  # 落库后缓冲清空，解除触顶标记
        return len(batch)
