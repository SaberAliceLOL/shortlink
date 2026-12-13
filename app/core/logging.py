"""结构化日志 + request_id 全链路追踪（Week 7）。

## 为什么日志要 JSON

容器化部署下日志进的是 `docker logs` / Loki / ELK，人肉 `grep` 只是应急手段。
JSON 让"按 request_id 串起一次请求的所有日志"、"按 status>=500 过滤"
这类操作变成结构化查询，而不是正则碰运气。

## request_id 从哪来

两种来源，优先级从高到低：
  1. 上游（Nginx / 网关）已经带了 `X-Request-ID` → 直接复用。
     这是分布式追踪的前提：一次用户请求穿过多个服务，全链路同一个 ID。
  2. 没有 → 本服务生成一个（uuid4 前 16 位足够，日志里不用全 32 位）。

**为什么不用 uuid 全量**：日志行越短越好读，16 位十六进制碰撞概率在
单机日志量级下可忽略（10^19 空间）。

## 响应头要回传 request_id

客户端报障时能提供 request_id，运维就能一把捞出全链路日志。
这是"可观测性"从"能查"到"好查"的关键一步，成本只有一行代码。

## 实现方式：ContextVar 而不是参数传递

如果靠函数参数传 request_id，它会污染每一个函数签名（从路由到 service
到 cache 到 DB 层），而且第三方库（SQLAlchemy、redis）根本传不进去。
ContextVar 是 asyncio 原生的上下文隔离机制，天然按协程隔离——
两个并发请求不会串 ID。
"""

from __future__ import annotations

import json
import logging
import sys
import time
import uuid
from contextvars import ContextVar
from typing import Any

from starlette.middleware.base import BaseHTTPMiddleware, RequestResponseEndpoint
from starlette.requests import Request
from starlette.responses import Response

# 请求上下文：中间件写入，日志格式化器读取
request_id_var: ContextVar[str] = ContextVar("request_id", default="-")
client_ip_var: ContextVar[str] = ContextVar("client_ip", default="-")


class JsonFormatter(logging.Formatter):
    """把 LogRecord 序列化为单行 JSON。

    字段设计：时间戳、级别、logger 名、消息、request_id、client_ip，
    以及任何通过 `extra=` 传入的自定义字段（如 code、status、duration_ms）。
    """

    # LogRecord 自带的属性，不属于"业务字段"，不能重复输出
    _RESERVED = frozenset(
        {
            "name",
            "msg",
            "args",
            "levelname",
            "levelno",
            "pathname",
            "filename",
            "module",
            "exc_info",
            "exc_text",
            "stack_info",
            "lineno",
            "funcName",
            "created",
            "msecs",
            "relativeCreated",
            "thread",
            "threadName",
            "processName",
            "process",
            "taskName",
            "message",
            "asctime",
        }
    )

    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "ts": time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(record.created))
            + f".{int(record.msecs):03d}",
            "level": record.levelname,
            "logger": record.name,
            "msg": record.getMessage(),
            "request_id": request_id_var.get(),
        }
        ip = client_ip_var.get()
        if ip != "-":
            payload["client_ip"] = ip

        # 自定义字段（logger.info("...", extra={"code": c})）
        for key, value in record.__dict__.items():
            if key not in self._RESERVED and not key.startswith("_"):
                payload[key] = value

        if record.exc_info:
            payload["exc"] = self.formatException(record.exc_info)

        # ensure_ascii=False：中文直接输出，日志文件可读性优先于字节数
        return json.dumps(payload, ensure_ascii=False, default=str)


def configure_logging(*, json_logs: bool = True, level: str = "INFO") -> None:
    """配置根 logger。幂等——重复调用只替换 handler，不叠加。"""
    root = logging.getLogger()
    root.setLevel(level)
    # 清掉已有的 handler，防止 uvicorn 的默认 handler 与我们叠加导致双份日志
    for handler in list(root.handlers):
        root.removeHandler(handler)

    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(JsonFormatter() if json_logs else DevFormatter())
    root.addHandler(handler)

    # 第三方库降噪：uvicorn 的 access log 由我们的中间件替代（它不带 request_id）
    for noisy in ("uvicorn.access", "sqlalchemy.engine"):
        logging.getLogger(noisy).setLevel(logging.WARNING)


class DevFormatter(logging.Formatter):
    """本地开发用：单行可读文本，带 request_id。"""

    def format(self, record: logging.LogRecord) -> str:
        ts = time.strftime("%H:%M:%S", time.localtime(record.created))
        rid = request_id_var.get()
        base = f"{ts} {record.levelname:<7} [{rid}] {record.name}: {record.getMessage()}"
        if record.exc_info:
            base += "\n" + self.formatException(record.exc_info)
        return base


def new_request_id() -> str:
    """生成一个短 request_id（16 位十六进制）。"""
    return uuid.uuid4().hex[:16]


class RequestContextMiddleware(BaseHTTPMiddleware):
    """为每个请求建立上下文：request_id、client_ip，并记录访问日志与指标。

    用纯 ASGI 中间件而不是 `@app.middleware("http")`：
    BaseHTTPMiddleware 会为每个请求包一层 task，在极端高并发下
    （几万 QPS）有可测量的开销。但本项目量级下它的可读性优势更重要，
    且 Week 5 的压测已证明瓶颈不在中间件层。这里选可读性。
    """

    async def dispatch(self, request: Request, call_next: RequestResponseEndpoint) -> Response:
        # request_id：优先复用上游的（分布式追踪前提）
        rid = request.headers.get("x-request-id") or new_request_id()
        token_rid = request_id_var.set(rid)

        # client_ip：与路由层用同一套 XFF 解析逻辑
        from app.services.client_ip import client_ip_from_xff

        ip = client_ip_from_xff(
            request.headers.get("x-forwarded-for"),
            request.client.host if request.client else None,
        )
        token_ip = client_ip_var.set(ip)

        started = time.perf_counter()
        status_code = 500  # 异常时默认 500（call_next 抛异常就走到 except）
        try:
            response = await call_next(request)
            status_code = response.status_code
            response.headers["X-Request-ID"] = rid
            return response
        except Exception:
            # 未捕获异常：记一条带完整堆栈的 error，再原样抛出交给框架处理
            logging.getLogger("app.request").exception(
                "请求处理异常",
                extra={
                    "method": request.method,
                    "path": request.url.path,
                    "duration_ms": round((time.perf_counter() - started) * 1000, 2),
                },
            )
            raise
        finally:
            duration_ms = (time.perf_counter() - started) * 1000
            # 路由模板而不是实际路径：短码是无限值，不能进指标标签
            route = request.scope.get("route")
            route_path = getattr(route, "path", request.url.path)

            from app.core.metrics import HTTP_REQUESTS, REDIRECT_LATENCY, SHORTEN_LATENCY

            HTTP_REQUESTS.labels(
                route=route_path, method=request.method, status=str(status_code)
            ).inc()

            # 访问日志：每条请求一行，带 request_id 与耗时
            # 4xx 用 warning 会淹没日志（404 是正常业务形态），统一 info
            logging.getLogger("app.access").info(
                "request",
                extra={
                    "method": request.method,
                    "path": request.url.path,
                    "status": status_code,
                    "duration_ms": round(duration_ms, 2),
                    "route": route_path,
                },
            )

            # 延迟直方图按路由分
            seconds = duration_ms / 1000
            if route_path == "/{code}":
                REDIRECT_LATENCY.observe(seconds)
            elif route_path == "/api/shorten":
                SHORTEN_LATENCY.observe(seconds)

            request_id_var.reset(token_rid)
            client_ip_var.reset(token_ip)
