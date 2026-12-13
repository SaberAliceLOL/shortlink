"""Week 6：访问统计聚合与真实 IP 解析的测试。"""

from __future__ import annotations

from collections.abc import AsyncIterator

import pytest
import pytest_asyncio
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.models import Base
from app.services.client_ip import client_ip_from_xff
from app.services.hit_counter import BatchWriter, LocalCounter

# ---- LocalCounter：纯内存聚合 ------------------------------------------------


async def test_counter_aggregates_same_code() -> None:
    counter = LocalCounter(max_codes=100, flush_threshold=10)
    for _ in range(5):
        counter.incr("abcde")
    assert counter.pending_codes == 1
    assert counter.snapshot() == {"abcde": 5}


async def test_counter_tracks_distinct_codes() -> None:
    counter = LocalCounter(max_codes=100, flush_threshold=10)
    counter.incr("abcde")
    counter.incr("abcde")
    counter.incr("fghij")
    assert counter.snapshot() == {"abcde": 2, "fghij": 1}


async def test_snapshot_clears_buffer() -> None:
    counter = LocalCounter(max_codes=100, flush_threshold=10)
    counter.incr("abcde")
    first = counter.snapshot()
    second = counter.snapshot()
    assert first == {"abcde": 1}
    assert second == {}  # 取走后清空，防止重复计数


async def test_restore_merges_after_failed_flush() -> None:
    counter = LocalCounter(max_codes=100, flush_threshold=10)
    counter.incr("abcde")
    batch = counter.snapshot()
    counter.incr("abcde")  # 失败期间又有新访问
    counter.incr("fghij")
    counter.restore(batch)
    assert counter.snapshot() == {"abcde": 2, "fghij": 1}


async def test_overflow_flag_set_at_max_codes() -> None:
    counter = LocalCounter(max_codes=3, flush_threshold=100)
    for code in ["abcde", "fghij", "klmno"]:
        counter.incr(code)
    assert counter.overflowed is True
    assert counter.should_flush is True


async def test_should_flush_by_threshold() -> None:
    counter = LocalCounter(max_codes=100, flush_threshold=2)
    counter.incr("abcde")
    assert counter.should_flush is False
    counter.incr("fghij")
    assert counter.should_flush is True


# ---- BatchWriter：批量落库 ---------------------------------------------------


@pytest_asyncio.fixture
async def stat_factory() -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    """SQLite 替身（含 url_stat 表）。"""
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield async_sessionmaker(engine, expire_on_commit=False)
    await engine.dispose()


async def test_writer_upserts_counts(stat_factory) -> None:
    counter = LocalCounter()
    for _ in range(3):
        counter.incr("abcde")
    counter.incr("fghij")
    writer = BatchWriter(stat_factory, counter, is_sqlite=True)

    written = await writer.flush()
    assert written == 2

    async with stat_factory() as s:
        rows = (await s.execute(text("SELECT code, hit_count FROM url_stat ORDER BY code"))).all()
    assert rows == [("abcde", 3), ("fghij", 1)]
    # flush 成功后缓冲清空
    assert counter.pending_codes == 0


async def test_writer_accumulates_across_flushes(stat_factory) -> None:
    counter = LocalCounter()
    writer = BatchWriter(stat_factory, counter, is_sqlite=True)

    counter.incr("abcde")
    counter.incr("abcde")
    await writer.flush()

    counter.incr("abcde")  # 第二轮
    await writer.flush()

    async with stat_factory() as s:
        row = (await s.execute(text("SELECT hit_count FROM url_stat WHERE code='abcde'"))).first()
    assert row is not None and row[0] == 3  # 2 + 1，原子累加不是覆盖


async def test_writer_returns_zero_on_empty(stat_factory) -> None:
    """空缓冲直接返回 0：连 session 都不该开。"""
    writer = BatchWriter(stat_factory, LocalCounter(), is_sqlite=True)
    assert await writer.flush() == 0


async def test_writer_restores_on_failure() -> None:
    """落库失败时数据必须还回缓冲，下一轮重试——统计允许延迟，不允许丢。"""

    class BrokenFactory:
        def __call__(self):
            raise RuntimeError("DB down")

    counter = LocalCounter()
    counter.incr("abcde")
    writer = BatchWriter(BrokenFactory(), counter, is_sqlite=True)  # type: ignore[arg-type]

    written = await writer.flush()
    assert written == 0
    assert counter.pending_codes == 1  # 数据还在
    assert counter.snapshot() == {"abcde": 1}
    assert writer.last_error is not None


# ---- 真实 IP 解析 ------------------------------------------------------------


@pytest.mark.parametrize(
    ("xff", "expected"),
    [
        ("203.0.113.7", "203.0.113.7"),
        # 客户端伪造最左值，从右往左取第一个非内网
        ("1.2.3.4, 203.0.113.9", "203.0.113.9"),
        # 多层代理
        ("1.2.3.4, 198.51.100.2, 203.0.113.9", "203.0.113.9"),
        # 全是内网（内网直连）：取最近的一跳
        ("10.0.0.5, 172.17.0.1", "172.17.0.1"),
        # 带端口
        ("203.0.113.5:4433", "203.0.113.5"),
        # IPv6 带方括号端口
        ("[2001:db8::1]:8080", "2001:db8::1"),
        # 垃圾值跳过
        ("garbage, 203.0.113.8", "203.0.113.8"),
        # 空
        ("", "unknown"),
    ],
)
async def test_client_ip_from_xff(xff: str, expected: str) -> None:
    assert client_ip_from_xff(xff) == expected


async def test_client_ip_fallback() -> None:
    assert client_ip_from_xff(None, "198.51.100.1") == "198.51.100.1"
    assert client_ip_from_xff("", "198.51.100.1") == "198.51.100.1"


async def test_client_ip_spoofed_leftmost_ignored() -> None:
    """核心安全断言：攻击者伪造最左 IP 不影响结果。"""
    forged = "9.9.9.9"  # 攻击者写的
    real = "203.0.113.42"  # Nginx 追加的
    assert client_ip_from_xff(f"{forged}, {real}") == real


# ---- 统计查询接口 ------------------------------------------------------------


async def test_stats_endpoint_empty(http) -> None:
    resp = await http.get("/api/stats/abcde")
    assert resp.status_code == 200
    body = resp.json()
    assert body["exists"] is False
    assert body["hit_count"] == 0


async def test_stats_endpoint_reads_aggregate(http, service, hit_counter) -> None:
    """统计接口读 url_stat 聚合表；计数由 flush 落库后可见。"""

    from app.services.hit_counter import BatchWriter

    code = (await http.post("/api/shorten", json={"url": "https://example.com/s"})).json()["code"]
    for _ in range(4):
        await http.get(f"/{code}", follow_redirects=False)

    # 用测试库落库（接口测试的 session_factory 在 client fixture 里）
    factory = service._session_factory
    assert factory is not None
    writer = BatchWriter(factory, hit_counter, is_sqlite=True)
    await writer.flush()

    body = (await http.get(f"/api/stats/{code}")).json()
    assert body["exists"] is True
    assert body["hit_count"] == 4
    assert body["last_hit_at"] is not None


async def test_redirect_302_headers(http) -> None:
    """302 而非 301：统计依赖每次访问都回来打一次（路线图 Week 6）。"""
    code = (await http.post("/api/shorten", json={"url": "https://example.com/x"})).json()["code"]
    resp = await http.get(f"/{code}", follow_redirects=False)
    assert resp.status_code == 302
    assert resp.headers["location"] == "https://example.com/x"
    # 302 不缓存：301 会被浏览器永久缓存，之后再也不回来，统计彻底失真
    assert "cache-control" not in resp.headers or "max-age" not in resp.headers.get(
        "cache-control", ""
    )
