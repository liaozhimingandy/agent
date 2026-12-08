"""适配器基类：把 ``TraceData`` 归一化成可序列化的字典。

子类通常只需要实现 ``send``（怎么把数据交给后端），序列化与字段裁剪在基类
完成，保证各后端看到的字段完全一致 —— 换后端时不会出现"这个字段那边没有"
的隐性差异。
"""

from __future__ import annotations

from dataclasses import asdict
from typing import Any

from ..contract import SpanData, TraceData


class BaseExporter:
    name = "base"

    def export(self, trace: TraceData) -> None:
        self.send(self.to_dict(trace))

    # ---- 子类实现 ----
    def send(self, payload: dict[str, Any]) -> None:  # pragma: no cover - 抽象
        raise NotImplementedError

    def flush(self, timeout: float | None = None) -> None:
        return None

    def close(self) -> None:
        return None

    # ---- 归一化 ----
    @staticmethod
    def to_dict(trace: TraceData) -> dict[str, Any]:
        return {
            "trace_id": trace.trace_id,
            "key": trace.key,
            "name": trace.name,
            "status": trace.status,
            "started_ns": trace.started_ns,
            "ended_ns": trace.ended_ns,
            "duration_ms": round(trace.duration_ms, 3),
            "run_id": trace.run_id,
            "thread_id": trace.thread_id,
            "user_id": trace.user_id,
            "graph_id": trace.graph_id,
            "env": trace.env,
            "tags": trace.tags,
            "sampled": trace.sampled,
            "sample_reason": trace.sample_reason,
            "forced": trace.forced,
            "dropped_spans": trace.dropped_spans,
            "attributes": trace.attributes(),
            "inputs": trace.inputs,
            "outputs": trace.outputs,
            "spans": [BaseExporter._span_dict(span) for span in trace.spans],
        }

    @staticmethod
    def _span_dict(span: SpanData) -> dict[str, Any]:
        data = asdict(span)
        data["duration_ms"] = round(span.duration_ms, 3)
        return data
