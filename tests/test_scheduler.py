"""Week 8：补齐 stats_scheduler 与 tasks 的测试。

这两个模块覆盖率低不是"不重要"，恰恰相反——它们是**后台异步逻辑**，
出错时没有用户请求会告诉你。用测试锁住行为比靠人眼 review 可靠。

stats_scheduler 的重点是生命周期：start/stop 幂等、关闭时收尾 flush、
异常不冒泡。tasks 的重点是 SQL 构造正确（方言坑）与事件循环桥接。
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator

import pytest_asyncio
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.models import Base
from app.services.hit_counter import BatchWriter, LocalCounter
from app.services.stats_scheduler import StatsFlusher


@pytest_asyncio.fixture
async def stat_factory() -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield async_sessionmaker(engine, expire_on_commit=False)
    await engine.dispose()


# ---- StatsFlusher 生命周期 ---------------------------------------------------


async def test_flush_once_writes_buffer(stat_factory) -> None:
    counter = LocalCounter()
    writer = BatchWriter(stat_factory, counter, is_sqlite=True)
    flusher = StatsFlusher(writer, interval_seconds=0.05)

    counter.incr("abcde")
    counter.incr("abcde")
    written = await flusher.flush_once()

    assert written == 1
    assert flusher.flushes == 1
    assert flusher.total_written == 1
    async with stat_factory() as s:
        row = (await s.execute(text("SELECT hit_count FROM url_stat WHERE code='abcde'"))).first()
    assert row is not None and row[0] == 2


async def test_flush_once_empty_returns_zero(stat_factory) -> None:
    writer = BatchWriter(stat_factory, LocalCounter(), is_sqlite=True)
    flusher = StatsFlusher(writer, interval_seconds=0.05)
    assert await flusher.flush_once() == 0
    assert flusher.flushes == 0


async def test_start_is_idempotent(stat_factory) -> None:
    writer = BatchWriter(stat_factory, LocalCounter(), is_sqlite=True)
    flusher = StatsFlusher(writer, interval_seconds=0.05)
    flusher.start()
    task1 = flusher._task
    flusher.start()  # 第二次不应创建新任务
    assert flusher._task is task1
    await flusher.stop()


async def test_stop_flushes_remaining(stat_factory) -> None:
    """关闭时最后一次 flush：优雅关闭不丢计数（lifespan 里靠这个兜底）。"""
    counter = LocalCounter()
    writer = BatchWriter(stat_factory, counter, is_sqlite=True)
    flusher = StatsFlusher(writer, interval_seconds=10)  # 长间隔，确保循环不会自己 flush
    flusher.start()
    counter.incr("abcde")  # 在 stop 前一刻写入

    await flusher.stop()

    async with stat_factory() as s:
        row = (await s.execute(text("SELECT hit_count FROM url_stat WHERE code='abcde'"))).first()
    assert row is not None and row[0] == 1


async def test_stop_without_start_is_safe(stat_factory) -> None:
    writer = BatchWriter(stat_factory, LocalCounter(), is_sqlite=True)
    flusher = StatsFlusher(writer, interval_seconds=1)
    await flusher.stop()  # 不该抛异常


async def test_loop_flushes_periodically(stat_factory) -> None:
    counter = LocalCounter()
    writer = BatchWriter(stat_factory, counter, is_sqlite=True)
    flusher = StatsFlusher(writer, interval_seconds=0.05)
    flusher.start()
    try:
        counter.incr("abcde")
        # 等两轮以上，让循环至少 flush 一次
        await asyncio.sleep(0.25)
    finally:
        await flusher.stop()

    assert flusher.flushes >= 1
    async with stat_factory() as s:
        row = (await s.execute(text("SELECT hit_count FROM url_stat WHERE code='abcde'"))).first()
    assert row is not None and row[0] >= 1


async def test_loop_survives_flush_exception(stat_factory, monkeypatch) -> None:
    """后台循环里的异常绝不能冒泡到事件循环（否则整个调度器静默死掉）。"""
    writer = BatchWriter(stat_factory, LocalCounter(), is_sqlite=True)
    flusher = StatsFlusher(writer, interval_seconds=0.05)
    calls = {"n": 0}

    async def boom() -> int:
        calls["n"] += 1
        raise RuntimeError("模拟落库爆炸")

    monkeypatch.setattr(writer, "flush", boom)
    flusher.start()
    try:
        await asyncio.sleep(0.25)
        # 循环还活着：说明异常被吞掉并继续下一轮
        assert calls["n"] >= 1
        assert flusher._task is not None and not flusher._task.done()
    finally:
        # stop 会再调一次 flush（也是 boom），需要能正常收尾
        await flusher.stop()


async def test_concurrent_flush_single_flight(stat_factory) -> None:
    """并发 flush 必须串行（单飞），否则同一批数据会被写两次。"""
    counter = LocalCounter()
    writer = BatchWriter(stat_factory, counter, is_sqlite=True)
    flusher = StatsFlusher(writer, interval_seconds=10)
    for _ in range(10):
        counter.incr("abcde")

    results = await asyncio.gather(flusher.flush_once(), flusher.flush_once())
    # 第一次写入 10，第二次缓冲已空 → 0
    assert sorted(results) == [0, 1]
    async with stat_factory() as s:
        row = (await s.execute(text("SELECT hit_count FROM url_stat WHERE code='abcde'"))).first()
    assert row is not None and row[0] == 10  # 不是 20


# ---- Celery 任务 ------------------------------------------------------------


def test_celery_app_configured() -> None:
    from app.tasks import celery_app

    assert celery_app.conf.task_serializer == "json"
    assert celery_app.conf.worker_prefetch_multiplier == 1
    assert celery_app.conf.task_acks_late is True
    # 定时任务必须在 beat_schedule 里
    assert "flush-hit-stats" in celery_app.conf.beat_schedule
    assert "cleanup-expired-stats" in celery_app.conf.beat_schedule


def test_cleanup_stale_stats_sql(monkeypatch) -> None:
    """清理任务的时间边界在 Python 侧算好再传参。

    这是 Week 6 踩过的方言坑：`INTERVAL :days DAY` 的 :days 是标识符位置，
    MySQL 不接受绑定，SQLite 没有 INTERVAL。这里锁住"传 datetime 参数"的行为。
    """
    from datetime import datetime, timedelta

    captured: dict[str, object] = {}

    class FakeSession:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def execute(self, stmt, params=None):
            captured["sql"] = str(stmt)
            captured["params"] = params

            class R:
                rowcount = 3

            return R()

        async def commit(self):
            return None

    class FakeFactory:
        def __call__(self):
            return FakeSession()

    import app.tasks as tasks_mod

    monkeypatch.setattr(tasks_mod, "settings", tasks_mod.settings)
    monkeypatch.setattr("app.core.deps.AsyncSessionLocal", FakeFactory())

    result = tasks_mod.cleanup_stale_stats.run()

    assert result == {"deleted": 3}
    assert "DELETE FROM url_stat" in str(captured["sql"])
    # 必须传 datetime 参数而不是 INTERVAL 关键字
    assert isinstance(captured["params"], dict)
    cutoff = captured["params"]["cutoff"]  # type: ignore[index]
    assert isinstance(cutoff, datetime)
    # 截止时间应该在"保留天数"之前
    expected = datetime.now() - timedelta(days=tasks_mod.settings.stats_retention_days)
    assert abs((cutoff - expected).total_seconds()) < 60


def test_flush_hit_stats_task_runs() -> None:
    """Celery 任务的同步入口能跑通（内部用 asyncio.run 桥接）。

    这里不连真 DB：用 monkeypatch 换掉 hit_writer.flush。
    """
    import app.core.deps as deps

    called = {"n": 0}

    async def fake_flush() -> int:
        called["n"] += 1
        return 2

    original = deps.hit_writer.flush
    deps.hit_writer.flush = fake_flush  # type: ignore[method-assign]
    try:
        import app.tasks as tasks_mod

        result = tasks_mod.flush_hit_stats.run()
        assert result == {"codes": 2}
        assert called["n"] == 1
    finally:
        deps.hit_writer.flush = original  # type: ignore[method-assign]
