"""Week 6 压测：同步写 vs 异步批写的 QPS 差距。

这是路线图要的"把 N 次随机写变成 1 次批量写"的量化证据。

三种统计形态：
  A. 同步写  每请求一次 UPDATE url_stat（本脚本模拟：直接 UPDATE 累加）
  B. Redis   每请求一次 RPUSH（Week 3 的旧做法，对照用）
  C. 内存聚合 每请求一次 dict 自增 + 每 5 秒批量 upsert（Week 6 实际方案）

用法（先起依赖）：
    docker compose up -d && uv run alembic upgrade head
    uv run python -m scripts.bench_stats
"""

from __future__ import annotations

import asyncio
import statistics
import sys
import time

from redis.asyncio import from_url
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.core.config import get_settings
from app.services.base62 import encode
from app.services.hit_counter import BatchWriter, LocalCounter

HOT_CODES = 50
CONCURRENCY = 100
REQUESTS = 4000


async def _prepare(settings, factory) -> list[str]:
    """造 50 个热点短码（直插，不走发号器，省时间）。"""
    base = 62**4
    codes = [encode(base + i) for i in range(HOT_CODES)]
    async with factory() as s:
        await s.execute(text("DELETE FROM url_map"))
        await s.execute(text("DELETE FROM url_stat"))
        await s.execute(
            text("INSERT INTO url_map (code, url) VALUES (:c, :u)"),
            [{"c": c, "u": f"https://example.com/hot/{i}"} for i, c in enumerate(codes)],
        )
        await s.commit()
    return codes


async def _run(work, codes: list[str]) -> tuple[float, float, float]:
    """并发跑 work(code)，返回 (QPS, P50ms, P99ms)。"""
    latencies: list[float] = []
    lock = asyncio.Lock()
    idx = 0

    async def worker() -> None:
        nonlocal idx
        while True:
            async with lock:
                if idx >= REQUESTS:
                    return
                i = idx
                idx += 1
            code = codes[i % len(codes)]
            t0 = time.perf_counter()
            await work(code)
            async with lock:
                latencies.append((time.perf_counter() - t0) * 1000)

    started = time.perf_counter()
    await asyncio.gather(*(worker() for _ in range(CONCURRENCY)))
    total = time.perf_counter() - started
    latencies.sort()
    return (
        round(len(latencies) / total, 1),
        round(statistics.median(latencies), 2),
        round(latencies[int(len(latencies) * 0.99)], 2),
    )


async def bench_sync_write(factory) -> tuple[float, float, float]:
    """A. 每请求一次 UPDATE：模拟"直接写 MySQL"的统计。"""

    async def work(code: str) -> None:
        async with factory() as s:
            await s.execute(
                text(
                    "INSERT INTO url_stat (code, hit_count, last_hit_at, updated_at) "
                    "VALUES (:c, 1, NOW(), NOW()) "
                    "ON DUPLICATE KEY UPDATE hit_count = hit_count + 1, "
                    "last_hit_at = NOW(), updated_at = NOW()"
                ),
                {"c": code},
            )
            await s.commit()

    return await _run(work, [encode(62**4 + i) for i in range(HOT_CODES)])


async def bench_redis_push(redis, codes: list[str]) -> tuple[float, float, float]:
    """B. 每请求一次 RPUSH（Week 3 旧做法）。"""

    async def work(code: str) -> None:
        await redis.rpush("hits", f"{code}|{int(time.time() * 1000)}")

    return await _run(work, codes)


async def bench_local_aggregate(
    writer: BatchWriter, codes: list[str]
) -> tuple[float, float, float]:
    """C. 每请求一次 dict 自增（Week 6 实际方案）。"""

    async def work(code: str) -> None:
        writer.counter.incr(code)

    result = await _run(work, codes)
    # 收尾落库（只做一次，证明数据确实进了 DB）
    written = await writer.flush()
    print(f"    批量落库：{written} 个短码一次写完")
    return result


async def main() -> int:
    settings = get_settings()
    engine = create_async_engine(settings.mysql_dsn, pool_size=50, max_overflow=50)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    redis = from_url(settings.redis_url, decode_responses=True, max_connections=300)

    try:
        async with engine.connect() as conn:
            await conn.execute(text("SELECT 1"))
    except Exception as e:
        print(f"连不上 MySQL：{e}", file=sys.stderr)
        return 1

    codes = await _prepare(settings, factory)
    await redis.flushdb()
    print(f"热点短码 {len(codes)} 个，并发 {CONCURRENCY}，每轮 {REQUESTS} 次访问\n")

    results = []
    print("[A] 同步写：每请求一次 UPDATE url_stat")
    results.append(("A. 同步写（每请求 UPDATE）", *await bench_sync_write(factory)))

    print("[B] Redis RPUSH：每请求一次网络往返（Week 3 旧做法）")
    results.append(("B. Redis RPUSH", *await bench_redis_push(redis, codes)))

    counter = LocalCounter()
    writer = BatchWriter(factory, counter)
    print("[C] 内存聚合 + 批量 upsert（Week 6 方案）")
    results.append(("C. 内存聚合 + 批量写", *await bench_local_aggregate(writer, codes)))

    print(f"\n{'统计形态':<28}{'QPS':>10}{'P50(ms)':>10}{'P99(ms)':>10}")
    print("-" * 58)
    for name, qps, p50, p99 in results:
        print(f"{name:<28}{qps:>10}{p50:>10}{p99:>10}")
    print()

    await redis.aclose()
    await engine.dispose()
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
