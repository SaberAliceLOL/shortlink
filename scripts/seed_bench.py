"""压测数据准备：往 url_map 里灌足够的短码（热点结构可控）。

Locust 启动时从库里读真实短码（scripts/locustfile.py），
所以压测前必须有一批数据——而且分布要可控：
  前 5%  = 热点码（被 Zipf 采样压得更狠）
  后半段 = 冷数据

用法：
    uv run python -m scripts.seed_bench --count 2000
"""

from __future__ import annotations

import argparse
import asyncio
import sys

from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

from app.core.config import get_settings
from app.services.idgen import SegmentIDGen


async def seed(count: int) -> None:
    settings = get_settings()
    engine = create_async_engine(settings.mysql_dsn)
    from sqlalchemy.ext.asyncio import async_sessionmaker

    factory = async_sessionmaker(engine, expire_on_commit=False)
    idgen = SegmentIDGen(factory, "shortlink")

    # 清场：压测数据要可复现，旧的残留会让"热点集合"每轮都不同
    async with factory() as s:
        await s.execute(text("DELETE FROM url_map"))
        await s.commit()

    BATCH = 500
    made = 0
    while made < count:
        rows = []
        for _ in range(min(BATCH, count - made)):
            code = await idgen.next_code()
            rows.append((code, f"https://example.com/bench/{made}"))
            made += 1
        async with factory() as s:
            await s.execute(
                text("INSERT INTO url_map (code, url) VALUES (:c, :u)"),
                [{"c": c, "u": u} for c, u in rows],
            )
            await s.commit()
    await engine.dispose()
    print(f"已灌入 {made} 条压测短码")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--count", type=int, default=2000)
    args = parser.parse_args()
    sys.exit(asyncio.run(seed(args.count)))
