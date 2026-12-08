"""trace 上下文：把 LangGraph 的 run config 翻译成与厂商无关的上下文。

注入点只有一个（节点包装器 / 运行时入口），业务节点不需要关心自己属于哪条
trace、用户是谁 —— 这些信息在包装层从 ``RunnableConfig`` 里取一次，之后所有
子 span 通过 contextvars 继承。

contextvars 选型说明：LangGraph 同步节点在独立线程执行，但包装器是在**该线程
内部**设置的上下文，节点里的 LLM/HTTP span 都能继承；跨线程不会串味。
"""

from __future__ import annotations

import uuid
from contextvars import ContextVar, Token
from dataclasses import dataclass, field
from typing import Any

# 高优先级任务强制上报的标记值
HIGH_PRIORITY = "high"
FORCE_TAG = "trace:force"

_CTX: ContextVar["TraceContext | None"] = ContextVar("trace_context", default=None)


@dataclass(frozen=True, slots=True)
class TraceContext:
    """一条 trace 的归属信息（不可变，跨 span 共享）。"""

    key: str  # 会话键：run_id 优先，其次 thread_id，最后随机
    run_id: str = ""
    thread_id: str = ""
    user_id: str = ""
    graph_id: str = ""
    node: str = ""
    priority: str = ""
    force: bool = False
    env: str = "dev"
    tags: tuple[str, ...] = field(default_factory=tuple)

    @property
    def trace_id(self) -> str:
        """trace_id：run_id 是 UUID 时直接复用其 32 位十六进制。

        这样 OTel / Langfuse 侧按 run_id 派生的 trace 与本层 trace 能对齐，
        换后端后历史数据仍可用同一个 id 关联。
        """
        compact = self.run_id.replace("-", "")
        if len(compact) == 32:
            try:
                int(compact, 16)
                return compact
            except ValueError:
                pass
        return uuid.uuid5(uuid.NAMESPACE_URL, f"agent-trace:{self.key}").hex


def _first(*values: Any) -> str:
    for value in values:
        if value:
            return str(value)
    return ""


def from_config(
    config: Any, *, node: str = "", env: str = "dev"
) -> TraceContext:
    """从 LangGraph 的 RunnableConfig 提取上下文；缺字段一律降级为空串。

    可用的键（Aegra 在 ``create_run_config`` 里注入）：
        configurable.thread_id / run_id / graph_id / assistant_id / user_id
        metadata.user_id / metadata.priority / metadata.trace_force
        tags: 含 ``trace:force`` 时强制上报
    """
    cfg = config if isinstance(config, dict) else {}
    configurable = cfg.get("configurable") or {}
    metadata = cfg.get("metadata") or {}
    tags = cfg.get("tags") or []
    tag_list = tuple(str(tag) for tag in tags) if isinstance(tags, (list, tuple)) else ()

    run_id = _first(configurable.get("run_id"), cfg.get("run_id"))
    thread_id = _first(configurable.get("thread_id"))
    user_id = _first(
        configurable.get("user_id"),
        metadata.get("user_id"),
        metadata.get("user_identity"),
        metadata.get("langfuse_user_id"),
    )
    graph_id = _first(configurable.get("graph_id"), metadata.get("graph_id"))
    priority = _first(metadata.get("priority"), configurable.get("priority")).lower()

    forced = (
        bool(metadata.get("trace_force"))
        or FORCE_TAG in tag_list
        or priority == HIGH_PRIORITY
    )
    key = run_id or thread_id or f"anon-{uuid.uuid4().hex}"

    return TraceContext(
        key=key,
        run_id=run_id,
        thread_id=thread_id,
        user_id=user_id,
        graph_id=graph_id,
        node=node,
        priority=priority,
        force=forced,
        env=env,
        tags=tag_list,
    )


def current() -> TraceContext | None:
    return _CTX.get()


def bind(ctx: TraceContext) -> Token:
    return _CTX.set(ctx)


def reset(token: Token) -> None:
    try:
        _CTX.reset(token)
    except (ValueError, RuntimeError):
        # 跨线程 reset 会抛 ValueError；追踪层不允许把这类问题抛给业务
        pass
