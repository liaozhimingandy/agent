"""追踪层的数据契约：与厂商无关的 span / trace 模型。

这一层只描述"一次执行里发生了什么"，不出现 langsmith / langfuse / otel 的
任何概念。适配器负责把 ``TraceData`` 翻译成各家的数据结构，因此换后端时
业务代码与数据模型都不用动。

术语：
    Trace  一次图执行（run）的完整调用树；
    Span   树上的一个节点（图节点、LLM 调用、外部 HTTP、人工审核）；
    Attr   键值对，统一用点分命名（``llm.model`` / ``node.name``）—— 放**指标与元数据**；
    IO     span 的输入/输出内容 —— 放**业务数据**（state、提示词、模型回复）。

属性与 IO 分开的原因：
    属性是扁平的、可聚合的（token 数、模型名、状态码），后端可以建索引；
    IO 是结构化的、体积大、需要脱敏与预算控制，后端只做展示。
    LangSmith 把前者写进 ``extra.metadata``、后者写进 ``inputs`` / ``outputs``；
    OTel 前者是 span attributes、后者是 ``input.value`` / ``output.value``。
    混在一起会导致"要么指标被大文本淹没，要么大文本被当成标签建索引"。
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Any, Protocol, runtime_checkable

# ---- span 类型（映射到各家 run_type / span kind）----
KIND_RUN = "run"
KIND_NODE = "node"
KIND_LLM = "llm"
KIND_TOOL = "tool"
KIND_HTTP = "http"
KIND_REVIEW = "review"


class Status:
    """trace / span 的终态。"""

    OK = "ok"
    ERROR = "error"
    INTERRUPTED = "interrupted"  # 人工 interrupt 暂停，不是失败
    CANCELLED = "cancelled"


@dataclass(slots=True)
class SpanData:
    """一个已结束的 span。"""

    span_id: str
    parent_id: str | None
    name: str
    kind: str
    start_ns: int
    end_ns: int
    status: str = Status.OK
    attributes: dict[str, Any] = field(default_factory=dict)
    # 输入/输出：已完成脱敏、截断与预算裁剪，可直接序列化
    inputs: dict[str, Any] | None = None
    outputs: dict[str, Any] | None = None
    events: list[dict[str, Any]] = field(default_factory=list)
    error: str | None = None

    @property
    def duration_ms(self) -> float:
        return max(0.0, (self.end_ns - self.start_ns) / 1_000_000)


@dataclass(slots=True)
class TraceData:
    """一次执行的完整快照，交给 Exporter 落库/上报。"""

    trace_id: str
    key: str  # 去重/聚合用的业务键（run_id 优先）
    name: str
    status: str
    started_ns: int
    ended_ns: int
    run_id: str = ""
    thread_id: str = ""
    user_id: str = ""
    graph_id: str = ""
    env: str = ""
    tags: list[str] = field(default_factory=list)
    spans: list[SpanData] = field(default_factory=list)
    # trace 级输入/输出：由会话收尾时从 span 推导（入口节点的输入 / 出口节点的输出），
    # 对应 LangSmith 根 run 的 inputs / outputs —— 列表页一眼能看到"这次跑了什么"。
    inputs: dict[str, Any] | None = None
    outputs: dict[str, Any] | None = None
    # 采样与降级信息：事后排查"为什么这条没上报"时唯一可靠依据
    sampled: bool = False
    sample_reason: str = ""
    forced: bool = False
    dropped_spans: int = 0

    @property
    def duration_ms(self) -> float:
        return max(0.0, (self.ended_ns - self.started_ns) / 1_000_000)

    def attributes(self) -> dict[str, Any]:
        """trace 级公共属性（各适配器都会写到根 span 上）。"""
        attrs: dict[str, Any] = {
            "trace.env": self.env,
            "trace.status": self.status,
            "trace.span_count": len(self.spans),
            "trace.dropped_spans": self.dropped_spans,
            "trace.sample_reason": self.sample_reason,
        }
        if self.thread_id:
            attrs["thread_id"] = self.thread_id
            # Langfuse 只把 langfuse_* 前缀提升为 trace 级字段，这里一并给出
            attrs["langfuse_session_id"] = self.thread_id
        if self.run_id:
            attrs["run_id"] = self.run_id
        if self.user_id:
            attrs["user_id"] = self.user_id
            attrs["langfuse_user_id"] = self.user_id
        if self.graph_id:
            attrs["graph_id"] = self.graph_id
        return attrs


@runtime_checkable
class Exporter(Protocol):
    """后端适配器契约。

    实现要求：
        - ``export`` 可以在任意线程被调用，必须自包含（不要依赖调用方线程状态）；
        - 失败直接抛异常，由上报器统一计数并熔断，**不要自己吞掉再假装成功**；
        - ``export`` 里不要做重试，重试策略属于上报器，适配器只管翻译与投递。
    """

    name: str

    def export(self, trace: TraceData) -> None: ...

    def flush(self, timeout: float | None = None) -> None: ...

    def close(self) -> None: ...


def now_ns() -> int:
    return time.time_ns()
