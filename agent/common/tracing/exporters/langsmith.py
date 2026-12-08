"""LangSmith 适配器：把归一化 trace 重建成 RunTree 并一次性投递。

为什么是"重建"而不是"边跑边发"：
    本层要做 tail-based 采样（error / interrupt 才翻案上报），边跑边发就等于
    先付了流量再决定要不要 —— 重建方式把"发不发"的决策留在收尾时刻。

实现要点：
    - 用 ``RunTree.create_child`` 建树，父子关系与 ``dotted_order`` 由 SDK 维护，
      不手写 dotted_order（那是内部格式，版本升级容易坏）；
    - ``post(exclude_child_runs=False)`` 递归投递，一条 trace 一次网络往返；
    - ``auto_batch_tracing=False``：批量语义由本层的上报线程负责，避免 SDK 再起
      一个后台线程与队列，也便于统一熔断；
    - 任何网络/序列化异常都向上抛，由上报器计数并熔断（适配器不自己重试）。
"""

from __future__ import annotations

import uuid
from datetime import datetime, timezone
from typing import Any

from ...logger import logger
from ..contract import KIND_LLM, KIND_TOOL, Status
from .base import BaseExporter

# 本层 kind -> LangSmith run_type
_RUN_TYPE = {
    KIND_LLM: "llm",
    KIND_TOOL: "tool",
    "http": "tool",
}


def _dt(ns: int) -> datetime:
    return datetime.fromtimestamp(ns / 1_000_000_000, tz=timezone.utc)


def _as_uuid(value: str) -> uuid.UUID:
    """span_id 归一化成 UUID；非法值退回随机 UUID（不能让一条脏数据阻断上报）。"""
    try:
        return uuid.UUID(hex=value)
    except (ValueError, AttributeError):
        return uuid.uuid4()


class LangSmithExporter(BaseExporter):
    name = "langsmith"

    def __init__(self, *, api_key: str, endpoint: str, project: str) -> None:
        if not api_key:
            raise RuntimeError("LANGSMITH_API_KEY 未配置")
        from langsmith import Client
        from langsmith.utils import Retry

        self._project = project or "agent"
        # 重试交给本层上报器统一管（熔断/退避），这里关掉 SDK 的重试：
        # 否则后端不可达时单条 trace 会被 SDK 拖住几十秒，堵死上报线程。
        self._client = Client(
            api_url=endpoint or None,
            api_key=api_key,
            auto_batch_tracing=False,
            timeout_ms=10_000,
            retry_config=Retry(total=False, connect=0, read=0, status=0),
        )

    def send(self, payload: dict[str, Any]) -> None:
        trace = payload
        root = self._build(trace)
        if root is None:
            return
        root.post(exclude_child_runs=False)

    # ---- 重建调用树 ----
    def _build(self, trace: dict[str, Any]):
        from langsmith.run_trees import RunTree

        try:
            root = RunTree(
                name=trace["name"],
                run_type="chain",
                inputs={},
                outputs={},
                start_time=_dt(trace["started_ns"]),
                client=self._client,
                project_name=self._project,
                tags=list(trace.get("tags") or []),
                extra={"metadata": trace.get("attributes") or {}},
            )
        except Exception as exc:
            logger.warning(f"[tracing] LangSmith 根 run 构造失败：{exc}")
            return None

        nodes: dict[str, Any] = {}
        for span in trace.get("spans") or []:
            parent = nodes.get(span.get("parent_id") or "") or root
            try:
                child = parent.create_child(
                    name=span["name"],
                    run_type=_RUN_TYPE.get(span["kind"], "chain"),
                    run_id=_as_uuid(span["span_id"]),
                    start_time=_dt(span["start_ns"]),
                    inputs={},
                    tags=[],
                    extra={"metadata": span.get("attributes") or {}},
                )
                child.end(
                    outputs={},
                    error=span.get("error"),
                    end_time=_dt(span["end_ns"]),
                    status="interrupted" if span.get("status") == Status.INTERRUPTED else None,
                )
            except Exception as exc:
                logger.debug(f"[tracing] LangSmith span 构造失败（跳过）：{exc}")
                continue
            nodes[span["span_id"]] = child

        root.end(
            outputs={},
            error=None if trace["status"] != Status.ERROR else "trace failed",
            end_time=_dt(trace["ended_ns"]),
            status="interrupted" if trace["status"] == Status.INTERRUPTED else None,
        )
        return root

    def flush(self, timeout: float | None = None) -> None:
        return None

    def close(self) -> None:
        return None


__all__ = ["LangSmithExporter"]
