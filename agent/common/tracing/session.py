"""Trace 会话与 Span 实现：把执行过程累积成 ``TraceData``。

一个会话对应一次图执行（run）。span 用 contextvars 维护父子关系：进入
``span()`` 时把当前 span 压栈，退出时弹栈，因此嵌套调用自动成树，业务代码
不需要显式传 parent。

会话收尾有两种触发方式：
    - 显式：``trace_run()`` 退出、节点抛异常/中断时立即收尾；
    - 兜底：所有 span 已结束且空闲超过 ``TRACE_IDLE_FLUSH_SECONDS``，
      由后台清理线程收尾（Aegra 直接调图，拿不到 run 结束事件，只能这样）。
"""

from __future__ import annotations

import threading
import uuid
from contextvars import ContextVar
from typing import Any, Callable

from .contract import KIND_RUN, SpanData, Status, TraceData, now_ns
from .context import TraceContext
from .sanitize import sanitize_attrs, sanitize_io, sanitize
from .settings import TracingSettings
from ..logger import logger

# 当前 span（按线程/协程隔离），用于自动推导 parent
_CURRENT_SPAN: ContextVar["Span | None"] = ContextVar("trace_current_span", default=None)

_MAX_ERROR_CHARS = 500


class Span:
    """一个 span 的句柄；支持 ``with`` 语法，也支持手动 end。"""

    __slots__ = (
        "_session",
        "_name",
        "_kind",
        "_span_id",
        "_parent_id",
        "_start_ns",
        "_attrs",
        "_inputs",
        "_outputs",
        "_events",
        "_status",
        "_error",
        "_ended",
        "_token",
    )

    def __init__(
        self,
        session: "TraceSession",
        name: str,
        kind: str,
        parent_id: str | None,
        attributes: dict[str, Any] | None,
    ) -> None:
        self._session = session
        self._name = name
        self._kind = kind
        self._span_id = uuid.uuid4().hex[:16]
        self._parent_id = parent_id
        self._start_ns = now_ns()
        self._attrs: dict[str, Any] = dict(attributes or {})
        self._inputs: dict[str, Any] | None = None
        self._outputs: dict[str, Any] | None = None
        self._events: list[dict[str, Any]] = []
        self._status = Status.OK
        self._error: str | None = None
        self._ended = False
        self._token = None

    # ---- 上下文管理 ----
    def __enter__(self) -> "Span":
        self._token = _CURRENT_SPAN.set(self)
        return self

    def __exit__(self, exc_type, exc, tb) -> bool:
        if self._token is not None:
            _CURRENT_SPAN.reset(self._token)
            self._token = None
        if exc is None:
            self.end()
        elif _is_interrupt(exc):
            # 人工 interrupt 是正常业务暂停，不能记成错误
            self._status = Status.INTERRUPTED
            self.end(Status.INTERRUPTED)
        else:
            self.record_exception(exc)
            self.end(Status.ERROR)
        return False  # 不吞异常，交给 LangGraph / 业务处理

    # ---- 属性 ----
    def set_attribute(self, key: str, value: Any) -> None:
        if self._ended:
            return
        self._attrs[key] = value

    def set_attributes(self, attributes: dict[str, Any] | None) -> None:
        if self._ended or not attributes:
            return
        self._attrs.update(attributes)

    # ---- 输入/输出 ----
    def set_inputs(self, value: Any) -> None:
        """记录 span 输入（节点 state / 消息列表 / 请求体）。

        在写入时**立即**脱敏与裁剪，而不是等收尾：一是避免长时间持有业务大对象
        的引用（trace 可能跨越几十秒的 LLM 调用），二是把 CPU 成本摊到各节点，
        不集中压在收尾线程上。
        """
        if self._ended or value is None:
            return
        self._inputs = self._session._sanitize_io(value)

    def set_outputs(self, value: Any) -> None:
        """记录 span 输出（节点返回的 update / 模型回复 / 响应体）。"""
        if self._ended or value is None:
            return
        self._outputs = self._session._sanitize_io(value)

    def add_event(self, name: str, **attributes: Any) -> None:
        if self._ended or len(self._events) >= 32:
            return
        self._events.append({"name": name, "time_ns": now_ns(), "attrs": attributes})

    def record_exception(self, exc: BaseException | str) -> None:
        if self._ended:
            return
        if isinstance(exc, BaseException):
            message = f"{type(exc).__name__}: {exc}"
        else:
            message = str(exc)
        self._error = message[:_MAX_ERROR_CHARS]
        self._status = Status.ERROR

    # ---- 收尾 ----
    def end(self, status: str | None = None) -> None:
        if self._ended:
            return
        self._ended = True
        if status is not None:
            self._status = status
        self._session._close_span(self)


def _trace_io(spans: list[SpanData], field_name: str) -> dict[str, Any] | None:
    """从 span 推导 trace 级输入/输出。

    规则：
        - 优先取显式 trace 边界 span（``trace_run`` 产生的 KIND_RUN）的 IO —— 那是
          调用方明确声明的"这次执行吃了什么、吐了什么"；
        - 否则取时间上的第一个（输入）/ 最后一个（输出）有 IO 的 span，也就是
          入口节点的 state 与出口节点的返回值。

    这样 LangSmith 列表页的根 run 不会是一片空白，点进去也能直接看到整条链路的
    起止数据，而不必逐个节点翻。
    """
    candidates = [span for span in spans if getattr(span, field_name)]
    if not candidates:
        return None
    for span in candidates:
        if span.kind == KIND_RUN:
            return getattr(span, field_name)
    if field_name == "outputs":
        # 输出按结束时间取最后一条：并行分支里 start 最早的不一定是最后完成的
        return getattr(max(candidates, key=lambda item: item.end_ns), field_name)
    return getattr(min(candidates, key=lambda item: item.start_ns), field_name)


def _is_interrupt(exc: BaseException | None) -> bool:
    if exc is None:
        return False
    try:
        from langgraph.errors import GraphBubbleUp, GraphInterrupt

        return isinstance(exc, (GraphInterrupt, GraphBubbleUp))
    except Exception:  # pragma: no cover - langgraph 版本差异兜底
        return type(exc).__name__ in ("GraphInterrupt", "GraphBubbleUp", "Interrupt")


class TraceSession:
    """一条 trace 的累积器；线程安全（同一 trace 可能有并发子任务）。"""

    def __init__(
        self,
        ctx: TraceContext,
        settings: TracingSettings,
        *,
        on_finish: Callable[["TraceSession", TraceData], None],
        allow_span: Callable[[], bool] | None = None,
    ) -> None:
        self.ctx = ctx
        self.trace_id = ctx.trace_id
        self._settings = settings
        self._on_finish = on_finish
        self._allow_span = allow_span
        self._lock = threading.RLock()
        self._spans: list[SpanData] = []
        self._open = 0
        self._dropped = 0
        self._status = Status.OK
        self._started_ns = now_ns()
        self._last_activity_ns = self._started_ns
        self._finished = False
        self.sampled = False
        self.sample_reason = ""

    # ---- 状态 ----
    def mark_status(self, status: str) -> None:
        """把会话终态提升到更严重的级别（error > interrupted > ok）。"""
        rank = {Status.OK: 0, Status.CANCELLED: 1, Status.INTERRUPTED: 2, Status.ERROR: 3}
        with self._lock:
            if rank.get(status, 0) > rank.get(self._status, 0):
                self._status = status

    @property
    def idle_seconds(self) -> float:
        with self._lock:
            return (now_ns() - self._last_activity_ns) / 1_000_000_000

    @property
    def can_finish_idle(self) -> bool:
        with self._lock:
            return not self._finished and self._open == 0

    # ---- IO ----
    def _sanitize_io(self, value: Any) -> dict[str, Any] | None:
        """统一走脱敏 + 预算裁剪（capture 开关在 sanitize_io 内部判定）。"""
        try:
            return sanitize_io(
                value,
                capture=self._settings.TRACE_CAPTURE_IO,
                max_text=self._settings.TRACE_MAX_TEXT,
                max_chars=self._settings.TRACE_MAX_IO_CHARS,
            )
        except Exception as exc:  # pragma: no cover - IO 采集不允许影响业务
            logger.debug(f"[tracing] IO 采集失败（已忽略）：{exc}")
            return None

    # ---- span ----
    def start_span(
        self, name: str, kind: str, attributes: dict[str, Any] | None = None
    ) -> Span:
        parent = _CURRENT_SPAN.get()
        parent_id = parent._span_id if parent is not None and parent._session is self else None
        with self._lock:
            if self._finished:
                return _DeadSpan()
            self._last_activity_ns = now_ns()
            if len(self._spans) >= self._settings.TRACE_MAX_SPANS_PER_TRACE:
                self._dropped += 1
                return _DeadSpan()
            if self._allow_span is not None and not self._allow_span():
                self._dropped += 1
                return _DeadSpan()
            self._open += 1
        return Span(self, name, kind, parent_id, attributes)

    def _close_span(self, span: Span) -> None:
        attrs = sanitize_attrs(span._attrs, max_text=self._settings.TRACE_MAX_TEXT)
        if span._error:
            attrs.setdefault("error", span._error)
        data = SpanData(
            span_id=span._span_id,
            parent_id=span._parent_id,
            name=span._name,
            kind=span._kind,
            start_ns=span._start_ns,
            end_ns=now_ns(),
            status=span._status,
            attributes=attrs,
            inputs=span._inputs,
            outputs=span._outputs,
            events=[dict(event) for event in span._events],
            error=span._error,
        )
        with self._lock:
            self._spans.append(data)
            self._open = max(0, self._open - 1)
            self._last_activity_ns = now_ns()
            if span._status != Status.OK:
                self.mark_status(span._status)

    # ---- 收尾 ----
    def finish(self, status: str | None = None) -> TraceData | None:
        """关闭会话并生成快照；重复调用只生效一次。"""
        with self._lock:
            if self._finished:
                return None
            self._finished = True
            if status:
                self.mark_status(status)
            spans = list(self._spans)
            dropped = self._dropped
            trace_status = self._status
            ended = now_ns()

        spans.sort(key=lambda item: item.start_ns)
        trace = TraceData(
            trace_id=self.trace_id,
            key=self.ctx.key,
            name=f"{self.ctx.graph_id or 'graph'}.run",
            status=trace_status,
            started_ns=self._started_ns,
            ended_ns=ended,
            run_id=self.ctx.run_id,
            thread_id=self.ctx.thread_id,
            user_id=self.ctx.user_id,
            graph_id=self.ctx.graph_id,
            env=self.ctx.env,
            tags=list(self.ctx.tags),
            spans=spans,
            inputs=_trace_io(spans, "inputs"),
            outputs=_trace_io(spans, "outputs"),
            sampled=self.sampled,
            sample_reason=self.sample_reason,
            forced=self.ctx.force,
            dropped_spans=dropped,
        )
        try:
            self._on_finish(self, trace)
        except Exception:  # pragma: no cover - 上报链路的兜底
            pass
        return trace

    @property
    def finished(self) -> bool:
        with self._lock:
            return self._finished


class _DeadSpan(Span):
    """超限/已收尾时返回的空 span：吞掉所有写入，避免业务判空。"""

    __slots__ = ()

    def __init__(self) -> None:  # type: ignore[super-init-not-called]
        self._session = None  # type: ignore[assignment]
        self._name = ""
        self._kind = ""
        self._span_id = "0" * 16
        self._parent_id = None
        self._start_ns = now_ns()
        self._attrs = {}
        self._inputs = None
        self._outputs = None
        self._events = []
        self._status = Status.OK
        self._error = None
        self._ended = True
        self._token = None

    def __enter__(self) -> "_DeadSpan":
        return self

    def __exit__(self, exc_type, exc, tb) -> bool:
        return False

    def set_attribute(self, key: str, value: Any) -> None:
        return None

    def set_attributes(self, attributes: dict[str, Any] | None) -> None:
        return None

    def set_inputs(self, value: Any) -> None:
        return None

    def set_outputs(self, value: Any) -> None:
        return None

    def add_event(self, name: str, **attributes: Any) -> None:
        return None

    def record_exception(self, exc: BaseException | str) -> None:
        return None

    def end(self, status: str | None = None) -> None:
        return None


__all__ = ["Span", "TraceSession", "sanitize"]
