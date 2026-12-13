"""ShortLink 入口。"""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import Depends, FastAPI, Response

from app.api.landing import router as landing_router
from app.api.shortlink import router as shortlink_router
from app.core.config import get_settings
from app.core.deps import engine, get_shortlink_service, hit_writer, redis_client
from app.core.logging import RequestContextMiddleware, configure_logging
from app.core.metrics import render_metrics
from app.services.shortlink_service import ShortlinkService
from app.services.stats_scheduler import StatsFlusher


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    # Week 7：结构化日志。放在 lifespan 里而不是模块导入时——
    # 测试会多次调用 create_app()，重复配置根 logger 会叠加 handler。
    settings = get_settings()
    configure_logging(json_logs=settings.app_env != "dev", level=settings.log_level)
    # Week 6：后台统计落库。Web 进程自己攒的计数必须自己 flush——
    # Celery worker 与 uvicorn 是不同进程，内存不共享。
    flusher = StatsFlusher(hit_writer, interval_seconds=settings.stats_flush_interval_seconds)
    flusher.start()
    app.state.stats_flusher = flusher
    yield
    # 关闭顺序有讲究：先停统计（把缓冲写完），再关连接池——
    # 反过来的话最后一次 flush 会拿不到连接，最近几秒的计数白攒。
    await flusher.stop()
    await engine.dispose()
    await redis_client.aclose()


def create_app() -> FastAPI:
    app = FastAPI(title="ShortLink", version="0.1.0", lifespan=lifespan)

    # Week 7：全链路 request_id + 访问日志 + HTTP 指标。
    # 中间件要加在路由注册之前（add_middleware 的语义就是"包住整个应用"）。
    app.add_middleware(RequestContextMiddleware)

    # 注意顺序：兜底路由 /{code} 会吃掉一切单段路径，所以 /health 必须先注册。
    # 顺带一提 "/health" 这六个字符全在 Base62 字符集里，如果注册在后面，
    # 访问它会被当成一个短码去查库，返回 404 而不是健康检查。
    @app.get("/health")
    async def health() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/metrics", include_in_schema=False)
    async def metrics() -> Response:
        """Prometheus 抓取端点。

        include_in_schema=False：它是给 Prometheus 的机器接口，不该出现在
        给用户看的 OpenAPI 文档里。
        """
        return Response(
            content=render_metrics(),
            media_type="text/plain; version=0.0.4; charset=utf-8",
        )

    # 缓存命中率/熔断状态快照。Week 7 起 Prometheus 指标是主口径，
    # 这个端点保留为"人肉排查时的单进程视图"（指标是聚合视图，不是替代）。
    @app.get("/internal/cache-stats")
    async def cache_stats(
        service: ShortlinkService = Depends(get_shortlink_service),
    ) -> dict[str, object]:
        return service.cache_stats()

    # 首页也必须先于 /{code} 注册，否则 "/" 会被当作空短码
    app.include_router(landing_router)
    app.include_router(shortlink_router)

    return app


app = create_app()
