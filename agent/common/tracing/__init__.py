"""追踪抽象层（对外唯一入口）。

业务/图代码只允许 ``from common.tracing import span, trace_run``；
**禁止**直接 ``import langsmith``、禁止把 ``@traceable`` / ``tracing_context``
写进节点。厂商相关代码全部收敛在 ``exporters/`` 下。

分层：

    contract   数据模型（TraceData / SpanData / Exporter 协议）
    context    从 RunnableConfig 提取 thread_id / user / 优先级 / 强制标记
    session    span 树累积与 trace 快照
    policy     采样（head + tail）、额度、熔断
    reporter   有界队列 + 后台线程，永不阻塞业务
    exporters  noop / jsonl / langsmith / otel
    instrument 节点包装器与函数式 API

典型用法::

    from common.tracing import span

    with span("外部接口", kind="http", url=url) as sp:
        sp.set_attribute("status_code", resp.status_code)
"""

from __future__ import annotations

from .contract import KIND_HTTP, KIND_LLM, KIND_NODE, KIND_REVIEW, KIND_RUN, KIND_TOOL, Status
from .core import configure as configure_tracing
from .core import get_core
from .instrument import (
    bind_trace_context,
    flush_traces,
    instrument_node,
    reset_trace_context,
    span,
    trace_run,
    trace_stats,
)
from .settings import TracingSettings

__all__ = [
    "span",
    "trace_run",
    "instrument_node",
    "flush_traces",
    "trace_stats",
    "bind_trace_context",
    "reset_trace_context",
    "configure_tracing",
    "get_core",
    "TracingSettings",
    "Status",
    "KIND_RUN",
    "KIND_NODE",
    "KIND_LLM",
    "KIND_TOOL",
    "KIND_HTTP",
    "KIND_REVIEW",
]
