"""进程内 L1 缓存：带 TTL 的手写 LRU，挡在 Redis 之前。

## 为什么要它（L2 Redis 已经有的情况下）

Redis 命中省掉的是一次 MySQL 往返；L1 命中省掉的是一次 Redis 往返。
短链的访问高度集中在少数热点码上（压测里 50 个短码吃掉全部流量），
进程内一次哈希查找的成本比任何网络往返都低一个数量级。
更关键的场景是 Redis 故障：熔断打开期间 L2 不可用，
但已装进 L1 的热点数据**照常服务**——降级不掉速。

## 为什么不用 functools.lru_cache

它没有 TTL、不能按键失效（只有整体 cache_clear）、拿不到分项统计；
这三个能力恰恰是缓存治理必需的。手写 60 行，
顺便把 LeetCode 146 的思路用到真实系统里。

## 为什么只缓存正结果（url 非 None）

负缓存一旦进了各 worker 的进程内存，新建短链时就无法跨进程失效——
worker B 的 L1 会把刚生成的真实链接打成 404，这是正确性事故。
正结果没有这个问题：短链不可变，本地留存的旧值不会"错"，只会"旧"。
（Redis 层的负缓存不受此限：store() 覆盖的是所有 worker 共享的同一个键。）

## 线程模型

uvicorn 单 worker = 单事件循环，字典操作没有并发竞争，不需要锁。
多 worker 各自持有独立 L1、互不可见——这正是负缓存不能进 L1 的原因，
也是 TTL 存在的理由：Week 6 的过期清理任务删得掉 DB 行和共享的 Redis 键，
删不掉别的进程的 L1，只能等它自然过期（TTL 即上限）。
"""

from __future__ import annotations

import time
from collections import OrderedDict
from collections.abc import Callable
from dataclasses import dataclass

MonoClock = Callable[[], float]


@dataclass
class LocalLRUStats:
    """分项统计。命中率是"要不要开 L1"的决策依据，必须可观测。"""

    hits: int = 0
    misses: int = 0
    expirations: int = 0
    evictions: int = 0

    @property
    def lookups(self) -> int:
        return self.hits + self.misses

    @property
    def hit_rate(self) -> float:
        total = self.lookups
        return 0.0 if total == 0 else round(self.hits / total, 4)


class LocalLRUCache:
    """带 TTL 的 LRU。get 是 O(1)（哈希 + move_to_end），put 摊还 O(1)。"""

    def __init__(
        self,
        *,
        maxsize: int = 10_000,
        ttl_seconds: float = 60.0,
        mono_clock: MonoClock = time.monotonic,
    ) -> None:
        if maxsize < 1:
            raise ValueError("maxsize 至少为 1")
        self._maxsize = maxsize
        self._ttl = ttl_seconds
        self._clock = mono_clock
        # code -> (url, expire_at)。OrderedDict 的顺序即"最近访问顺序"，
        # 最旧的在头部，popitem(last=False) 淘汰它。
        self._data: OrderedDict[str, tuple[str, float]] = OrderedDict()
        self.stats = LocalLRUStats()

    @property
    def size(self) -> int:
        return len(self._data)

    def get(self, code: str) -> str | None:
        """命中返回 url；未命中/已过期返回 None。"""
        node = self._data.get(code)
        if node is None:
            self.stats.misses += 1
            return None
        url, expire_at = node
        if self._clock() >= expire_at:
            # 惰性删除：过期条目在被访问时移除，不做后台扫描。
            # 副作用是"冷"的过期条目会占着内存直到被 LRU 淘汰——
            # maxsize 已经给了内存上界，这个代价可以接受。
            del self._data[code]
            self.stats.expirations += 1
            self.stats.misses += 1
            return None
        self._data.move_to_end(code)  # 最近使用移到尾部
        self.stats.hits += 1
        return url

    def put(self, code: str, url: str) -> None:
        """写入/覆盖。超出 maxsize 时淘汰最久未使用的条目。"""
        if code in self._data:
            self._data.move_to_end(code)
        self._data[code] = (url, self._clock() + self._ttl)
        while len(self._data) > self._maxsize:
            self._data.popitem(last=False)
            self.stats.evictions += 1

    def invalidate(self, code: str) -> None:
        """按键失效（写路径删缓存时调用）。不存在的键静默通过。"""
        self._data.pop(code, None)

    def clear(self) -> None:
        self._data.clear()
