"""OpenTelemetry 适配器：一条 trace 重建成 OTel span 树，走 OTLP 投递。

选 OTLP 而不是厂商 SDK 的原因：Langfuse、Phoenix、Tempo、Jaeger、Datadog 都收
OTLP，换厂商往往只是换 endpoint 与 header，本层代码零改动。

实现要点：
    - 通过自定义 ``IdGenerator`` 把本层 trace_id / span_id 原样注入，保证
      trace_id 与 run_id 派生的 id 一致（与 Aegra 原生 OTel 链路可对齐）；
    - 父子关系用 ``trace.set_span_in_context`` 传递，不依赖当前线程的活跃 span；
    - 属性值统一转成 OTel 支持的类型，``None`` 直接丢弃（否则 SDK 会告警）；
    - 输入/输出写 ``input.value`` / ``output.value``（OTel GenAI 语义约定，
      Langfuse、Phoenix、Arize 都按这两个键取内容），不写厂商私有字段；
    - 只建 provider，不 ``set_tracer_provider`` 全局，避免与 Aegra 自己的
      OTel 初始化互相覆盖。
"""

from __future__ import annotations

import threading
from typing import Any, Iterable

from opentelemetry.sdk.trace.id_generator import IdGenerator

from ..contract import KIND_LLM, KIND_TOOL, Status
from ..sanitize import dump_json
from .base import BaseExporter

# 单个 span 的 IO 属性上限：多数 OTLP 后端对单 span 有 32KB 量级的限制，
# 超出会被整条丢弃，宁可截断也不要丢 span。
_IO_ATTR_LIMIT = 6000

_OTEL_KIND = {
    KIND_LLM: "client",
    KIND_TOOL: "client",
    "http": "client",
}


def _parse_headers(raw: str) -> dict[str, str]:
    headers: dict[str, str] = {}
    for item in (raw or "").split(","):
        key, _, value = item.partition("=")
        if key.strip():
            headers[key.strip()] = value.strip()
    return headers


class _ReplayIdGenerator(IdGenerator):
    """按预置顺序吐出 trace_id / span_id 的 IdGenerator。"""

    def __init__(self) -> None:
        self._local = threading.local()

    def prepare(self, trace_id: int, span_ids: Iterable[int]) -> None:
        self._local.trace_id = trace_id
        self._local.span_ids = list(span_ids)
        self._local.cursor = 0

    def generate_span_id(self) -> int:
        span_ids = getattr(self._local, "span_ids", None)
        cursor = getattr(self._local, "cursor", 0)
        if not span_ids or cursor >= len(span_ids):
            return _random_id(8)
        self._local.cursor = cursor + 1
        return span_ids[cursor]

    def generate_trace_id(self) -> int:
        return getattr(self._local, "trace_id", 0) or _random_id(16)

    def is_trace_id_random(self) -> bool:
        # trace_id 由 run_id 派生，不是随机值；W3C traceparent 里不能标 random 位
        return False


def _random_id(size: int) -> int:
    import os

    return int.from_bytes(os.urandom(size), "big") or 1


class OtelExporter(BaseExporter):
    name = "otel"

    def __init__(
        self,
        *,
        endpoint: str,
        headers: str = "",
        service_name: str = "agent",
        span_exporter: Any | None = None,
    ) -> None:
        from opentelemetry.sdk.resources import Resource
        from opentelemetry.sdk.trace import TracerProvider
        from opentelemetry.sdk.trace.export import BatchSpanProcessor

        if span_exporter is None:
            if not endpoint:
                raise RuntimeError("TRACE_OTLP_ENDPOINT 未配置")
            from opentelemetry.exporter.otlp.proto.http.trace_exporter import (
                OTLPSpanExporter,
            )

            span_exporter = OTLPSpanExporter(
                endpoint=endpoint, headers=_parse_headers(headers) or None, timeout=10
            )

        self._ids = _ReplayIdGenerator()
        self._provider = TracerProvider(
            resource=Resource.create({"service.name": service_name}),
            id_generator=self._ids,  # type: ignore[arg-type]
        )
        self._provider.add_span_processor(BatchSpanProcessor(span_exporter))
        self._tracer = self._provider.get_tracer("agent.tracing")

    # ---- 投递 ----
    def send(self, payload: dict[str, Any]) -> None:
        from opentelemetry import trace as otel_trace
        from opentelemetry.trace import SpanKind, StatusCode

        spans = payload.get("spans") or []
        if not spans:
            return
        try:
            trace_id = int(payload["trace_id"], 16)
        except (KeyError, ValueError):
            trace_id = _random_id(16)
        self._ids.prepare(trace_id, [int(span["span_id"][-16:], 16) for span in spans])

        contexts: dict[str, Any] = {}
        root_ctx = None
        for span in spans:
            parent_id = span.get("parent_id")
            parent_ctx = contexts.get(parent_id or "") or root_ctx
            otel_span = self._tracer.start_span(
                name=span["name"],
                context=parent_ctx,
                kind=SpanKind.CLIENT if span["kind"] in _OTEL_KIND else SpanKind.INTERNAL,
                attributes=_with_io(_otel_attrs(span.get("attributes")), span),
                start_time=span["start_ns"],
            )
            if span.get("error") or span.get("status") == Status.ERROR:
                otel_span.set_status(StatusCode.ERROR, (span.get("error") or "")[:200])
            elif span.get("status") == Status.INTERRUPTED:
                otel_span.set_attribute("agent.status", Status.INTERRUPTED)
            otel_span.end(end_time=span["end_ns"])
            ctx = otel_trace.set_span_in_context(otel_span)
            contexts[span["span_id"]] = ctx
            if not parent_id:
                root_ctx = ctx

    def flush(self, timeout: float | None = None) -> None:
        try:
            self._provider.force_flush(int((timeout or 5) * 1000))
        except Exception:
            pass

    def close(self) -> None:
        try:
            self._provider.shutdown()
        except Exception:
            pass


def _with_io(attrs: dict[str, Any], span: dict[str, Any]) -> dict[str, Any]:
    """把输入/输出并入属性：``input.value`` / ``output.value``（OTel GenAI 约定）。"""
    for key, value in (("input.value", span.get("inputs")), ("output.value", span.get("outputs"))):
        if not value:
            continue
        text = dump_json(value)
        if len(text) > _IO_ATTR_LIMIT:
            text = text[:_IO_ATTR_LIMIT] + f"…[+{len(text) - _IO_ATTR_LIMIT} chars]"
        attrs[key] = text
    return attrs


def _otel_attrs(attrs: dict[str, Any] | None) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key, value in (attrs or {}).items():
        if value is None:
            continue
        if isinstance(value, (bool, int, float, str)):
            out[key] = value
        elif isinstance(value, (list, tuple)) and all(
            isinstance(item, (bool, int, float, str)) for item in value
        ):
            out[key] = list(value)
        else:
            out[key] = str(value)[:512]
    return out
