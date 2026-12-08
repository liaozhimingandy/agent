"""LangSmith 适配器：把归一化 trace 重建成 RunTree 并一次性投递。

为什么是"重建"而不是"边跑边发"：
    本层要做 tail-based 采样（error / interrupt 才翻案上报），边跑边发就等于
    先付了流量再决定要不要 —— 重建方式把"发不发"的决策留在收尾时刻。

字段映射（对齐官方 Run data format
https://docs.langchain.com/langsmith/run-data-format）：

    本层                      LangSmith run 字段
    ----------------------    -----------------------------------------------
    trace.trace_id            id（根 run 的 id 即 trace_id，必须显式传入）
    span.span_id              id（低 16 位十六进制，与 OTel span_id 对齐）
    span.name                 name
    kind                      run_type（llm / tool / chain）
    attributes                extra.metadata（指标与元数据，会被子 run 继承）
    inputs / outputs          inputs / outputs（业务内容，LLM 用 messages 格式）
    events                    events（{name, time, kwargs}）
    error                     error + status
    thread_id / user_id       extra.metadata（LangSmith 按 metadata 过滤会话）

LLM run 的三个额外要求（见官方 Log LLM calls）：
    1. ``run_type="llm"``；
    2. inputs/outputs 用 messages 格式（content 必须是字符串，否则 UI 不渲染）；
    3. ``extra.metadata`` 里带 ``ls_provider`` + ``ls_model_name``，且 outputs 里带
       ``usage_metadata`` —— 少了这两项，UI 的模型列、token 数、成本全是空的。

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
from ..contract import KIND_HTTP, KIND_LLM, KIND_TOOL, Status
from .base import BaseExporter

# 本层 kind -> LangSmith run_type（官方取值：chain / llm / tool / retriever /
# embedding / prompt / parser）。图节点与 trace 边界都是 chain，外部 HTTP 记 tool。
_RUN_TYPE = {
    KIND_LLM: "llm",
    KIND_TOOL: "tool",
    KIND_HTTP: "tool",
}


def _dt(ns: int) -> datetime:
    return datetime.fromtimestamp(ns / 1_000_000_000, tz=timezone.utc)


def _as_uuid(value: str | None) -> uuid.UUID:
    """把本层的十六进制 id 归一化成 UUID。

    本层 span_id 是 16 位十六进制（与 OTel 64-bit span_id 同源），而 ``uuid.UUID``
    要求 32 位，直接喂会抛 ValueError —— 以前这里静默退回随机 UUID，导致 LangSmith
    的 run id 与 OTel / 归档里的 id 对不上。现在左补零到 32 位，
    低 16 位保持不变，两个后端就能互相定位。
    """
    compact = str(value or "").replace("-", "").strip()
    if not compact:
        return uuid.uuid4()
    compact = compact.zfill(32)[-32:]
    try:
        return uuid.UUID(hex=compact)
    except ValueError:
        return uuid.uuid4()


def _usage_metadata(attrs: dict[str, Any]) -> dict[str, int] | None:
    """从 span 属性还原 token 用量（写入端见 common/llm.py 的 ``_usage_attrs``）。"""
    prompt = attrs.get("llm.tokens.input")
    completion = attrs.get("llm.tokens.output")
    total = attrs.get("llm.tokens.total")
    if prompt is None and completion is None and total is None:
        return None
    data = {
        "input_tokens": int(prompt or 0),
        "output_tokens": int(completion or 0),
    }
    data["total_tokens"] = int(total) if total is not None else (
        data["input_tokens"] + data["output_tokens"]
    )
    return data


def _events(span: dict[str, Any]) -> list[dict[str, Any]] | None:
    """本层 event -> LangSmith RunEvent（``{name, time, kwargs}``）。"""
    raw = span.get("events") or []
    if not raw:
        return None
    out: list[dict[str, Any]] = []
    for event in raw:
        name = str(event.get("name") or "event")
        time_ns = event.get("time_ns") or span.get("end_ns") or 0
        out.append(
            {
                "name": name,
                "time": _dt(int(time_ns)).isoformat(),
                "kwargs": dict(event.get("attrs") or {}),
            }
        )
    return out


class LangSmithExporter(BaseExporter):
    name = "langsmith"

    def __init__(
        self, *, api_key: str, endpoint: str, project: str, provider: str = "openai"
    ) -> None:
        if not api_key:
            raise RuntimeError("LANGSMITH_API_KEY 未配置")
        from langsmith import Client
        from langsmith.utils import Retry

        self._project = project or "agent"
        self._provider = provider or "openai"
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
        root = self._build(payload)
        if root is None:
            return
        root.post(exclude_child_runs=False)

    # ---- 重建调用树 ----
    def _build(self, trace: dict[str, Any]):
        from langsmith.run_trees import RunTree

        trace_id = _as_uuid(trace.get("trace_id"))
        try:
            root = RunTree(
                id=trace_id,  # 根 run 的 id 就是 trace_id，必须显式给
                name=trace["name"],
                run_type="chain",
                inputs=trace.get("inputs") or {},
                start_time=_dt(trace["started_ns"]),
                client=self._client,
                project_name=self._project,
                tags=list(trace.get("tags") or []),
                # 属性走 metadata：LangSmith 会把它继承给所有子 run，
                # 因此 thread_id / user_id 在任意节点上都能直接过滤
                extra={"metadata": trace.get("attributes") or {}},
            )
        except Exception as exc:
            logger.warning(f"[tracing] LangSmith 根 run 构造失败：{exc}")
            return None

        nodes: dict[str, Any] = {}
        for span in trace.get("spans") or []:
            parent = nodes.get(span.get("parent_id") or "") or root
            try:
                nodes[span["span_id"]] = self._build_span(parent, span)
            except Exception as exc:
                logger.debug(f"[tracing] LangSmith span 构造失败（跳过）：{exc}")
                continue

        root.end(
            outputs=trace.get("outputs") or {},
            error=_root_error(trace),
            end_time=_dt(trace["ended_ns"]),
            status="interrupted" if trace["status"] == Status.INTERRUPTED else None,
        )
        return root

    def _build_span(self, parent: Any, span: dict[str, Any]):
        """把一条 span 翻译成 child run，并按 run_type 补 LLM 专属字段。"""
        run_type = _RUN_TYPE.get(span.get("kind"), "chain")
        metadata = dict(span.get("attributes") or {})
        outputs = dict(span.get("outputs") or {})

        if run_type == "llm":
            model = metadata.get("llm.model") or metadata.get("llm.response.model")
            if model:
                metadata["ls_model_name"] = str(model)
            metadata.setdefault("ls_provider", self._provider)
            usage = _usage_metadata(metadata)
            if usage:
                # 官方推荐：usage_metadata 放在 run 的输出里（RunTree 没有独立字段），
                # metadata 里也留一份，兼容按 metadata 聚合的看板。
                metadata["usage_metadata"] = usage
                outputs.setdefault("usage_metadata", usage)
                outputs.setdefault(
                    "llm_output",
                    {
                        "token_usage": {
                            "prompt_tokens": usage["input_tokens"],
                            "completion_tokens": usage["output_tokens"],
                            "total_tokens": usage["total_tokens"],
                        },
                        "model_name": str(model) if model else self._provider,
                    },
                )

        child = parent.create_child(
            name=span["name"],
            run_type=run_type,
            run_id=_as_uuid(span["span_id"]),
            start_time=_dt(span["start_ns"]),
            inputs=span.get("inputs") or {},
            tags=[],
            extra={"metadata": metadata},
        )
        child.end(
            outputs=outputs,
            error=span.get("error"),
            end_time=_dt(span["end_ns"]),
            events=_events(span),
            status="interrupted" if span.get("status") == Status.INTERRUPTED else None,
        )
        return child

    def flush(self, timeout: float | None = None) -> None:
        return None

    def close(self) -> None:
        return None


def _root_error(trace: dict[str, Any]) -> str | None:
    """根 run 的错误信息：优先取真正失败的那个 span，比 "trace failed" 有用得多。"""
    if trace.get("status") == Status.ERROR:
        for span in trace.get("spans") or []:
            if span.get("error"):
                return str(span["error"])[:500]
        return "trace failed"
    return None


__all__ = ["LangSmithExporter"]
