"""追踪注入点：节点包装器 + 对外函数式 API。

**业务节点不需要任何改动**。节点 span 由 ``GraphBuilder`` 统一包装（见
``common/builder.py``），LLM span 由 ``common/llm.py`` 统一埋点；这里只负责
把"LangGraph 的一次节点执行"翻译成 span。

为什么包装器要伪造 ``__signature__``：
    LangGraph 通过 ``inspect.signature`` 判断节点是否接收 ``config``，并且只认
    ``RunnableConfig`` / ``Optional[RunnableConfig]`` 这几种注解（字符串注解也会
    被比对，但必须完全等于 ``"Optional[RunnableConfig]"`` 这类字面量）。
    我们的包装器统一声明成 ``(state, config=None)``，再按被包装函数是否真的
    接收 config 决定要不要转发 —— 这样两种节点签名都能拿到 thread_id。
"""

from __future__ import annotations

import functools
import inspect
from contextlib import contextmanager
from typing import Any, Callable, Iterator, Optional

from langchain_core.runnables import RunnableConfig

from .context import TraceContext, bind as bind_ctx, current, reset as reset_ctx
from .contract import KIND_RUN, Status
from .core import get_core

_NODE_SIGNATURE = inspect.Signature(
    parameters=[
        inspect.Parameter("state", inspect.Parameter.POSITIONAL_OR_KEYWORD),
        inspect.Parameter(
            "config",
            inspect.Parameter.POSITIONAL_OR_KEYWORD,
            default=None,
            annotation=Optional[RunnableConfig],
        ),
    ]
)


def _accepts_config(fn: Callable) -> bool:
    try:
        params = inspect.signature(fn).parameters
    except (TypeError, ValueError):  # pragma: no cover
        return False
    param = params.get("config")
    return param is not None and param.kind in (
        inspect.Parameter.POSITIONAL_OR_KEYWORD,
        inspect.Parameter.KEYWORD_ONLY,
    )


def instrument_node(name: str, fn: Callable) -> Callable:
    """把一个图节点包成"自动带 span"的节点。

    这里**总是**包装（不因当前未启用而跳过），原因有两点：
        - 内核可以在运行期重建（``configure_tracing``），包装期就固化 core 会
          让节点写进旧实例，统计与上报全错位；
        - 未启用时包装器只多一次 ``get_core().enabled`` 判断（纳秒级），
          换来"改环境变量即可生效"的一致性，比省这点开销重要。
    """
    if getattr(fn, "__tracing_instrumented__", False):
        return fn

    accepts_config = _accepts_config(fn)

    if inspect.iscoroutinefunction(fn):

        @functools.wraps(fn)
        async def async_wrapper(state, config=None):
            return await _run_async(name, fn, state, config, accepts_config)

        async_wrapper.__signature__ = _NODE_SIGNATURE  # type: ignore[attr-defined]
        async_wrapper.__tracing_instrumented__ = True  # type: ignore[attr-defined]
        return async_wrapper

    @functools.wraps(fn)
    def wrapper(state, config=None):
        core = get_core()
        if not core.enabled:
            return fn(state, config) if accepts_config else fn(state)
        token = bind_ctx(_ctx_from(config, name))
        ctx = current()
        terminal: str | None = None
        try:
            with core.span(name, "node", {"node.name": name}) as span:
                # 节点输入 = LangGraph 传进来的 state（整份，不是增量）：
                # 这是"这个节点看到了什么"的唯一真实来源，LangSmith 的节点卡片
                # 与 Playground 都依赖它。
                span.set_inputs(state)
                try:
                    result = fn(state, config) if accepts_config else fn(state)
                except BaseException as exc:
                    terminal = _mark_span(span, exc)
                    raise
                span.set_attribute("node.output_keys", _output_keys(result))
                # 节点输出 = 返回的 update（增量），不是合并后的 state
                span.set_outputs(result)
                return result
        finally:
            reset_ctx(token)
            # 必须在 span 关闭之后再收尾，否则快照里会缺当前节点这一条
            if terminal is not None and ctx is not None:
                core.finish(ctx.key, terminal)

    wrapper.__signature__ = _NODE_SIGNATURE  # type: ignore[attr-defined]
    wrapper.__tracing_instrumented__ = True  # type: ignore[attr-defined]
    return wrapper


async def _run_async(name, fn, state, config, accepts_config):
    core = get_core()
    if not core.enabled:
        return await (fn(state, config) if accepts_config else fn(state))
    token = bind_ctx(_ctx_from(config, name))
    ctx = current()
    terminal: str | None = None
    try:
        with core.span(name, "node", {"node.name": name}) as span:
            span.set_inputs(state)
            try:
                result = await (fn(state, config) if accepts_config else fn(state))
            except BaseException as exc:
                terminal = _mark_span(span, exc)
                raise
            span.set_attribute("node.output_keys", _output_keys(result))
            span.set_outputs(result)
            return result
    finally:
        reset_ctx(token)
        if terminal is not None and ctx is not None:
            core.finish(ctx.key, terminal)


def _ctx_from(config: Any, node: str) -> TraceContext:
    from .context import from_config

    env = get_core().settings.env
    return from_config(config, node=node, env=env)


def _mark_span(span, exc: BaseException) -> str:
    """给 span 定终态并返回会话终态。

    人工 interrupt 不是失败：记 ``interrupted``，仍然强制整条 trace 上报；
    resume 会生成新的 run_id，所以这里直接关掉当前会话是安全的。
    """
    from .session import _is_interrupt

    if _is_interrupt(exc):
        span.set_attribute("node.interrupted", True)
        return Status.INTERRUPTED
    span.record_exception(exc)
    return Status.ERROR


def _output_keys(result: Any) -> list[str]:
    if isinstance(result, dict):
        return [str(key) for key in list(result)[:16]]
    return [type(result).__name__]


# ---------------------------------------------------------------------------
# 对外 API：业务代码只允许用这几个函数
# ---------------------------------------------------------------------------
def span(name: str, *, kind: str = "span", **attributes: Any):
    """打开一个 span（上下文管理器）。未启用追踪时是零开销的空实现。

    用法::

        from common.tracing import span
        with span("ace_step.generate", kind="http", duration=duration) as sp:
            sp.set_attribute("task.id", task_id)
    """
    return get_core().span(name, kind, attributes)


@contextmanager
def trace_run(
    name: str = "run",
    *,
    graph_id: str = "",
    thread_id: str = "",
    run_id: str = "",
    user_id: str = "",
    force: bool = False,
    **attributes: Any,
) -> Iterator[Any]:
    """显式界定一条 trace 的边界（CLI / worker / 脚本入口用）。

    Aegra 直接调用图，拿不到 run 生命周期，那条路径靠"run_id 会话 + 空闲收尾"；
    自己控制执行边界的场景用这个上下文管理器更精确。
    """
    core = get_core()
    if not core.enabled:
        yield None
        return
    import uuid

    ctx = TraceContext(
        key=run_id or thread_id or f"run-{uuid.uuid4().hex}",
        run_id=run_id,
        thread_id=thread_id,
        user_id=user_id,
        graph_id=graph_id,
        force=force,
        env=core.settings.env,
    )
    token = bind_ctx(ctx)
    try:
        with core.span(name, KIND_RUN, attributes) as active:
            yield active
    finally:
        reset_ctx(token)
        core.finish(ctx.key)


def flush_traces(timeout: float | None = 5.0) -> bool:
    return get_core().flush(timeout=timeout)


def trace_stats() -> dict[str, Any]:
    return get_core().stats()


def bind_trace_context(config: Any, *, node: str = ""):
    """手动绑定上下文（框架外调用图时用），返回 token。"""
    return bind_ctx(_ctx_from(config, node))


def reset_trace_context(token) -> None:
    reset_ctx(token)


__all__ = [
    "instrument_node",
    "span",
    "trace_run",
    "flush_traces",
    "trace_stats",
    "bind_trace_context",
    "reset_trace_context",
]
