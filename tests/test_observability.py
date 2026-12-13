"""Week 7：可观测性测试——结构化日志、request_id、Prometheus 指标。"""

from __future__ import annotations

import json
import logging

from app.core.logging import JsonFormatter, client_ip_var, configure_logging, request_id_var


def _make_record(
    msg: str = "hello",
    *,
    level: int = logging.INFO,
    extra: dict | None = None,
) -> logging.LogRecord:
    record = logging.LogRecord(
        name="test.logger",
        level=level,
        pathname=__file__,
        lineno=10,
        msg=msg,
        args=(),
        exc_info=None,
    )
    for key, value in (extra or {}).items():
        setattr(record, key, value)
    return record


class TestJsonFormatter:
    def test_basic_fields(self) -> None:
        formatter = JsonFormatter()
        payload = json.loads(formatter.format(_make_record("你好")))

        assert payload["level"] == "INFO"
        assert payload["logger"] == "test.logger"
        assert payload["msg"] == "你好"  # ensure_ascii=False：中文不转义
        assert "ts" in payload
        assert "request_id" in payload

    def test_extra_fields_included(self) -> None:
        formatter = JsonFormatter()
        payload = json.loads(
            formatter.format(_make_record("request", extra={"status": 302, "duration_ms": 1.23}))
        )
        assert payload["status"] == 302
        assert payload["duration_ms"] == 1.23

    def test_request_id_from_contextvar(self) -> None:
        token = request_id_var.set("trace-abc")
        try:
            payload = json.loads(JsonFormatter().format(_make_record()))
            assert payload["request_id"] == "trace-abc"
        finally:
            request_id_var.reset(token)

    def test_client_ip_included_when_set(self) -> None:
        token = client_ip_var.set("203.0.113.9")
        try:
            payload = json.loads(JsonFormatter().format(_make_record()))
            assert payload["client_ip"] == "203.0.113.9"
        finally:
            client_ip_var.reset(token)

    def test_client_ip_omitted_when_unset(self) -> None:
        """没有客户端 IP 时不该输出 "-"（日志噪音）。"""
        payload = json.loads(JsonFormatter().format(_make_record()))
        assert "client_ip" not in payload

    def test_exception_is_serialized(self) -> None:
        try:
            raise ValueError("boom")
        except ValueError:
            import sys

            record = _make_record("failed", level=logging.ERROR)
            record.exc_info = sys.exc_info()
        payload = json.loads(JsonFormatter().format(record))
        assert "ValueError: boom" in payload["exc"]

    def test_reserved_fields_not_duplicated(self) -> None:
        """LogRecord 自带的 name/levelname 等不能被当成业务 extra 重复输出。"""
        payload = json.loads(JsonFormatter().format(_make_record()))
        # name 是 reserved（应保留 logger 字段），不该出现 "name": "test.logger"
        assert "name" not in payload


class TestConfigureLogging:
    def test_idempotent_handlers(self) -> None:
        """重复配置不应叠加 handler（否则日志出现多份）。"""
        configure_logging(json_logs=True)
        first = len(logging.getLogger().handlers)
        configure_logging(json_logs=True)
        assert len(logging.getLogger().handlers) == first == 1

    def test_noisy_loggers_reduced(self) -> None:
        configure_logging(json_logs=True)
        assert logging.getLogger("uvicorn.access").level >= logging.WARNING
        assert logging.getLogger("sqlalchemy.engine").level >= logging.WARNING


class TestRequestContextMiddleware:
    async def test_request_id_generated(self, http) -> None:
        resp = await http.get("/health")
        rid = resp.headers.get("x-request-id")
        assert rid is not None
        assert len(rid) == 16  # uuid4().hex[:16]

    async def test_request_id_reused_from_upstream(self, http) -> None:
        """上游带 X-Request-ID 时必须复用——这是分布式追踪的前提。"""
        resp = await http.get("/health", headers={"X-Request-ID": "upstream-trace-1"})
        assert resp.headers["x-request-id"] == "upstream-trace-1"

    async def test_request_id_distinct_across_requests(self, http) -> None:
        r1 = await http.get("/health")
        r2 = await http.get("/health")
        assert r1.headers["x-request-id"] != r2.headers["x-request-id"]


class TestMetricsEndpoint:
    async def test_metrics_exposed(self, http) -> None:
        resp = await http.get("/metrics")
        assert resp.status_code == 200
        assert "text/plain" in resp.headers["content-type"]
        body = resp.text
        assert "shortlink_http_requests_total" in body
        assert "shortlink_redirect_latency_seconds_bucket" in body

    async def test_request_counted_in_metrics(self, http) -> None:
        await http.get("/health")
        body = (await http.get("/metrics")).text
        # route 用模板而不是实际路径：/{code}，短码绝不进标签
        assert 'route="/health"' in body
        assert "shortlink_cache_breaker_open" in body
        assert "shortlink_stats_pending_codes" in body

    async def test_metrics_not_in_openapi(self, http) -> None:
        """/metrics 是机器接口，不该出现在给用户看的 OpenAPI 文档里。"""
        schema = (await http.get("/openapi.json")).json()
        assert "/metrics" not in schema["paths"]

    async def test_redirect_counted(self, http) -> None:
        code = (await http.post("/api/shorten", json={"url": "https://example.com/m"})).json()[
            "code"
        ]
        await http.get(f"/{code}", follow_redirects=False)
        body = (await http.get("/metrics")).text
        assert 'shortlink_redirects_total{result="ok"}' in body

    async def test_404_counted(self, http) -> None:
        await http.get("/zzzzz", follow_redirects=False)
        body = (await http.get("/metrics")).text
        assert 'shortlink_redirects_total{result="not_found"}' in body
