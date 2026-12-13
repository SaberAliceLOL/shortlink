"""Locust 压测：真实网络栈上的负载生成，用于建立正式基线。

与 scripts/bench_cache.py（进程内）/ bench_http.py（自制 asyncio 客户端）的分工：
  bench_cache  精确控制变量与回源计数，测**逻辑**收益
  bench_http   排除客户端框架开销，测裸 TCP 形态
  本脚本       Locust 标准工具链 + Web UI / 分布式施压，测**正式基线**
Locust 是业界负载测试的事实标准，会写它本身就是简历技能点。

用法（先起依赖与数据）：

    # 纯 CLI（无 UI）：
    uv run locust -f scripts/locustfile.py --headless \
        -u 100 -r 100 -t 30s -H http://127.0.0.1:8000 --csv baseline

    # 场景由环境变量切（逐项优化、每次只改一个变量的关键）：
    SCENARIO=read_hot    uv run locust ...   # 80% 热点读 / 20% 冷读（见 --env）
    SCENARIO=mixed       ...

数据口径：QPS 取 Locust 的 Total Req/s；P99 取 csv 的 99%ile。
服务端配置（CACHE_STRATEGY / LOCAL_CACHE_MAXSIZE / …）用 app/.env 覆盖，
启动命令见 docs/bench.md 的"复现"一节。
"""

from __future__ import annotations

import os
import random
import sys
from pathlib import Path

# 让 scripts/ 作为模块可导入（locust 的 -f 直接执行本文件，不带包上下文）
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from locust import HttpUser, between, task  # noqa: E402

# ---- 场景数据：进程启动时从库里读一批真实短码，模拟热点分布 ------------------
# 热点分布的依据：短链访问天然集中在少数码上（自身有 CDN/长尾特征）。
# Zipf(1.0) 近似"少数热点吃掉大部分流量"，比均匀随机更接近真实负载，
# 也能暴露出 L1（进程内）与 L2（Redis）各自的贡献。

HOT_CODES: list[str] = []
COLD_CODES: list[str] = []


def _load_codes() -> None:
    """从 MySQL 读已有短码。库为空时先跑 scripts/seed_bench.py。"""
    import asyncio

    from sqlalchemy import text
    from sqlalchemy.ext.asyncio import create_async_engine

    from app.core.config import get_settings

    async def _fetch() -> list[str]:
        engine = create_async_engine(get_settings().mysql_dsn)
        try:
            async with engine.connect() as conn:
                rows = await conn.execute(text("SELECT code FROM url_map ORDER BY code"))
                return [row[0] for row in rows]
        finally:
            await engine.dispose()

    codes = asyncio.run(_fetch())
    if not codes:
        raise SystemExit("url_map 是空的：先 uv run python -m scripts.seed_bench 准备压测数据")
    n = len(codes)
    HOT_CODES[:] = codes[: max(1, n // 20)]  # 前 5% 当热点
    COLD_CODES[:] = codes[n // 2 :]  # 后半段当冷数据（Zipf 尾部）
    print(f"压测数据：{n} 个短码（热点 {len(HOT_CODES)} / 冷 {len(COLD_CODES)}）", flush=True)


_ = _load_codes()

SCENARIO = os.getenv("SCENARIO", "read_hot")


def _zipf_pick(codes: list[str]) -> str:
    """按 Zipf(1.0) 从 codes 里选一个：第 k 热的码被选中概率 ∝ 1/k。

    逆变换采样：CDF(k) = H_k / H_n（调和级数前缀和），
    取 U ~ Uniform(0,1)，找第一个 CDF(k) >= U 的 k。
    O(n) 前缀和只在首次计算，之后每次 O(log n) 二分。
    """
    n = len(codes)
    if n == 1:
        return codes[0]
    prefix = _zipf_prefix(n)
    u = random.random() * prefix[-1]
    # bisect_left：u 落进第 k 个区间 [prefix[k-1], prefix[k]) 就选第 k 个
    import bisect

    k = bisect.bisect_right(prefix, u)
    return codes[min(k, n - 1)]


_zipf_cache: dict[int, list[float]] = {}


def _zipf_prefix(n: int) -> list[float]:
    """H_k 前缀和缓存：每次请求都重算是无谓的 CPU 浪费。"""
    cached = _zipf_cache.get(n)
    if cached is None:
        acc, out = 0.0, []
        for i in range(1, n + 1):
            acc += 1.0 / i
            out.append(acc)
        _zipf_cache[n] = out
        cached = out
    return cached


class ShortlinkUser(HttpUser):
    """一个虚拟用户 = 一个持续发请求的并发连接。

    wait_time 用 between(0, 0.05)：短链跳转是"人类点击"，间隔本来就该散；
    但压测要的是吞吐上界，50ms 内的随机间隔既有形态又不过分松散。
    """

    wait_time = between(0, 0.05)

    def _read_hot(self) -> None:
        code = _zipf_pick(HOT_CODES)
        # allow_redirects=False：被测对象是"返回 302"这个动作本身。
        # 跟随重定向会把流量打到目标站（example.com），既是外网噪音，
        # 又把 P50 拉到 300ms+ —— 施压端把被测系统的延迟完全掩盖了。
        with self.client.get(
            f"/{code}",
            catch_response=True,
            allow_redirects=False,
            name="GET /{code} [hot]",
        ) as resp:
            if resp.status_code not in (302, 404):
                resp.failure(f"unexpected status {resp.status_code}")

    def _read_cold(self) -> None:
        code = random.choice(COLD_CODES)
        with self.client.get(
            f"/{code}",
            catch_response=True,
            allow_redirects=False,
            name="GET /{code} [cold]",
        ) as resp:
            if resp.status_code not in (302, 404):
                resp.failure(f"unexpected status {resp.status_code}")

    if SCENARIO == "read_hot":
        # 纯读热点：对应"线上典型负载"——大流量都打在少数爆款短链上
        weight = 1

        @task(8)
        def hot(self) -> None:
            self._read_hot()

        @task(2)
        def cold(self) -> None:
            self._read_cold()

    elif SCENARIO == "mixed":
        # 混合负载：读为主 + 少量生成 + 少量 404（穿透形态）
        weight = 1

        @task(85)
        def read_hot(self) -> None:
            self._read_hot()

        @task(10)
        def read_cold(self) -> None:
            self._read_cold()

        @task(4)
        def create(self) -> None:
            with self.client.post(
                "/api/shorten",
                json={"url": f"https://example.com/locust/{random.randint(0, 10**6)}"},
                catch_response=True,
                name="POST /api/shorten",
            ) as resp:
                if resp.status_code != 201:
                    resp.failure(f"unexpected status {resp.status_code}")

        @task(1)
        def future(self) -> None:
            # 未来号（ID > 水位）：穿透形态里被前置过滤器直接拒的那类
            from app.services.base62 import encode

            code = encode(62**4 + 5_000_000 + random.randint(0, 1000))
            with self.client.get(
                f"/{code}",
                catch_response=True,
                allow_redirects=False,
                name="GET /{code} [404]",
            ) as resp:
                if resp.status_code != 404:
                    resp.failure(f"unexpected status {resp.status_code}")

    else:
        raise SystemExit(f"未知 SCENARIO: {SCENARIO}（可选 read_hot / mixed）")
