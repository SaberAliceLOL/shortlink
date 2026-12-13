"""L1 进程内 LRU 的测试：LRU 语义、TTL、统计、以及它不该缓存负结果。"""

from collections.abc import Callable

from fakeredis.aioredis import FakeRedis
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.services.cache import ShortlinkCache
from app.services.local_lru import LocalLRUCache


class FakeMonoClock:
    """可控单调时钟：让 TTL 在测试里立刻到期。"""

    def __init__(self, start: float = 0.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


# ---- 纯 LRU 语义 -----------------------------------------------------------


async def test_get_miss_returns_none_and_counts() -> None:
    cache = LocalLRUCache(maxsize=10, ttl_seconds=60)
    assert cache.get("aaaaa") is None
    assert cache.stats.misses == 1
    assert cache.stats.hit_rate == 0.0


async def test_put_then_get_roundtrip() -> None:
    cache = LocalLRUCache(maxsize=10, ttl_seconds=60)
    cache.put("aaaaa", "https://example.com")
    assert cache.get("aaaaa") == "https://example.com"
    assert cache.stats.hits == 1


async def test_overwrite_updates_value() -> None:
    cache = LocalLRUCache(maxsize=10, ttl_seconds=60)
    cache.put("aaaaa", "https://old")
    cache.put("aaaaa", "https://new")
    assert cache.get("aaaaa") == "https://new"
    assert cache.size == 1


async def test_ttl_expiration_is_lazy() -> None:
    clock = FakeMonoClock()
    cache = LocalLRUCache(maxsize=10, ttl_seconds=60, mono_clock=clock)
    cache.put("aaaaa", "https://example.com")
    clock.advance(60)  # 恰好到期（>= 判定）
    assert cache.get("aaaaa") is None
    assert cache.stats.expirations == 1
    assert cache.size == 0  # 惰性删除发生在访问时


async def test_ttl_not_expired_still_served() -> None:
    clock = FakeMonoClock()
    cache = LocalLRUCache(maxsize=10, ttl_seconds=60, mono_clock=clock)
    cache.put("aaaaa", "https://example.com")
    clock.advance(59.9)
    assert cache.get("aaaaa") == "https://example.com"


async def test_put_refreshes_ttl() -> None:
    clock = FakeMonoClock()
    cache = LocalLRUCache(maxsize=10, ttl_seconds=60, mono_clock=clock)
    cache.put("aaaaa", "https://example.com")
    clock.advance(50)
    cache.put("aaaaa", "https://example.com")  # 重写，TTL 从现在起算
    clock.advance(50)  # 距第一次写入 100s，但距重写只有 50s
    assert cache.get("aaaaa") is not None


async def test_lru_eviction_order() -> None:
    cache = LocalLRUCache(maxsize=3, ttl_seconds=60)
    for code in ["aaaaa", "bbbbb", "ccccc"]:
        cache.put(code, "https://example.com")
    cache.get("aaaaa")  # aaaaa 变成最近使用，bbbbb 成了最久未用
    cache.put("ddddd", "https://example.com")  # 超容量，淘汰 bbbbb
    assert cache.get("bbbbb") is None
    assert cache.get("aaaaa") is not None
    assert cache.stats.evictions == 1


async def test_get_moves_entry_to_recent() -> None:
    cache = LocalLRUCache(maxsize=2, ttl_seconds=60)
    cache.put("aaaaa", "u1")
    cache.put("bbbbb", "u2")
    cache.get("aaaaa")  # a:recent b:old
    cache.put("ccccc", "u3")  # 淘汰 bbbbb
    assert cache.get("bbbbb") is None
    assert cache.get("aaaaa") == "u1"


async def test_invalidate_removes_entry() -> None:
    cache = LocalLRUCache(maxsize=10, ttl_seconds=60)
    cache.put("aaaaa", "https://example.com")
    cache.invalidate("aaaaa")
    assert cache.get("aaaaa") is None
    cache.invalidate("nonexistent-code")  # 静默通过，不抛异常


async def test_maxsize_at_least_one() -> None:
    import pytest

    with pytest.raises(ValueError):
        LocalLRUCache(maxsize=0, ttl_seconds=60)


# ---- 与 ShortlinkCache 的集成 ----------------------------------------------


def make_cache(
    fake_redis: FakeRedis,
    settings,
    *,
    mono_clock: Callable[[], float] | None = None,
) -> ShortlinkCache:
    from app.core.config import Settings  # noqa: F401

    kwargs = {} if mono_clock is None else {"mono_clock": mono_clock}
    return ShortlinkCache(fake_redis, settings, **kwargs)  # type: ignore[arg-type]


async def test_l1_disabled_when_maxsize_zero(
    fake_redis: FakeRedis, settings, session_factory: async_sessionmaker
) -> None:
    from app.core.config import Settings

    disabled = Settings(**{**settings.model_dump(), "local_cache_maxsize": 0})
    cache = ShortlinkCache(fake_redis, disabled)
    assert cache.local_cache is None


async def test_resolve_fills_l1_on_l2_hit(
    fake_redis: FakeRedis, settings, session_factory: async_sessionmaker
) -> None:
    cache = make_cache(fake_redis, settings)
    await fake_redis.set("u:aaaaa", "9999999999999:https://example.com/l2")

    async def loader() -> str | None:
        raise AssertionError("L2 命中不应该回源")

    url = await cache.resolve("aaaaa", loader)
    assert url == "https://example.com/l2"
    assert cache.stats.hits == 1
    assert cache.local_cache is not None
    assert cache.local_cache.size == 1

    # 第二次应命中 L1，不再碰 Redis（删掉键来验证它没被读）
    await fake_redis.delete("u:aaaaa")
    url2 = await cache.resolve("aaaaa", loader)
    assert url2 == "https://example.com/l2"
    assert cache.stats.local_hits == 1


async def test_resolve_fills_l1_on_db_load(
    fake_redis: FakeRedis, settings, session_factory: async_sessionmaker
) -> None:
    cache = make_cache(fake_redis, settings)
    calls = []

    async def loader() -> str | None:
        calls.append(1)
        return "https://example.com/db"

    assert await cache.resolve("aaaaa", loader) == "https://example.com/db"
    assert await cache.resolve("aaaaa", loader) == "https://example.com/db"  # L1 命中
    assert len(calls) == 1  # 只回源一次
    assert cache.stats.local_hits == 1


async def test_negative_result_never_enters_l1(
    fake_redis: FakeRedis, settings, session_factory: async_sessionmaker
) -> None:
    """负缓存只允许留在 Redis（跨进程共享、store 可覆盖），
    进程内 L1 缓存"不存在"会在多 worker 下把真实链接打成 404。"""
    cache = make_cache(fake_redis, settings)

    async def loader() -> str | None:
        return None

    assert await cache.resolve("aaaaa", loader) is None
    assert cache.local_cache is not None
    assert cache.local_cache.size == 0


async def test_store_populates_l2_then_read_fills_l1(fake_redis: FakeRedis, settings) -> None:
    """新建短链的写入路径：只预热 L2（跨进程共享、负缓存可被覆盖），
    L1 留给读路径自然填充——store 填 L1 会短路逻辑过期的 stale 检测。
    """
    cache = make_cache(fake_redis, settings)
    await cache.store("aaaaa", "https://example.com/new")
    assert cache.local_cache is not None
    assert cache.local_cache.size == 0  # L1 仍为空

    async def loader() -> str | None:
        raise AssertionError("L2 已预热，不应回源")

    # 第一次读：L2 命中 → 回填 L1
    assert await cache.resolve("aaaaa", loader) == "https://example.com/new"
    assert cache.local_cache.get("aaaaa") == "https://example.com/new"
    assert cache.stats.hits == 1


async def test_invalidate_clears_both_layers(fake_redis: FakeRedis, settings) -> None:
    cache = make_cache(fake_redis, settings)
    await cache.store("aaaaa", "https://example.com/old")

    async def loader() -> str | None:
        return "https://example.com/fresh"

    await cache.invalidate("aaaaa")
    assert await cache.resolve("aaaaa", loader) == "https://example.com/fresh"


async def test_l1_serves_during_breaker_open(fake_redis: FakeRedis, settings, monkeypatch) -> None:
    """Redis 故障（熔断打开）时，L1 里的热点照常服务——降级不掉速。"""
    cache = make_cache(fake_redis, settings)
    await cache.store("aaaaa", "https://example.com/hot")

    async def loader() -> str | None:
        return "https://example.com/hot"

    # 先读一次把 L1 填上（读路径填充 L1）
    assert await cache.resolve("aaaaa", loader) == "https://example.com/hot"
    cache.breaker.trip()  # 现在模拟 Redis 挂掉

    async def no_touch() -> str | None:
        raise AssertionError("L1 命中 + 熔断打开，不应该碰存储")

    assert await cache.resolve("aaaaa", no_touch) == "https://example.com/hot"


async def test_l1_ttl_boundaries_with_clock(
    fake_redis: FakeRedis, settings, session_factory: async_sessionmaker
) -> None:
    """L1 过期后回 L2 拿（L2 未过期），并重新填充 L1。"""
    from app.core.config import Settings

    clock = FakeMonoClock()
    s = Settings(**{**settings.model_dump(), "local_cache_ttl_seconds": 60})
    cache = make_cache(fake_redis, s)
    await cache.store("aaaaa", "https://example.com/v1")

    clock.advance(61)  # L1 过期；L2 TTL 是 300s，还有效

    async def loader() -> str | None:
        raise AssertionError("L2 还没过期")

    # ShortlinkCache 用 time.time 做逻辑过期判断，L2 记录没过期 → 命中 L2 → 回填 L1
    assert await cache.resolve("aaaaa", loader) == "https://example.com/v1"
    assert cache.stats.hits == 1  # L2 命中
    assert cache.local_cache is not None
    assert cache.local_cache.get("aaaaa") == "https://example.com/v1"
