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

from .contract import SpanData, Status, TraceData, now_ns
from .context import TraceContext
from .sanitize import sanitize_attrs, sanitize
from .settings import TracingSettings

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

    def add_event(self, name: str, **attributes: Any) -> None:
        return None

    def record_exception(self, exc: BaseException | str) -> None:
        return None

    def end(self, status: str | None = None) -> None:
        return None


__all__ = ["Span", "TraceSession", "sanitize"]
