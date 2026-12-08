"""追踪层内核：会话注册表 + 采样/额度/上报的组装。

对外只暴露 ``get_core()``；业务侧通过 ``tracing`` 包的函数式 API 使用，
不直接持有 core 对象。

并发模型：
    - 会话表用一把粗锁（操作都是 dict 增删，纳秒级），不为性能做复杂分片；
    - 上报在独立线程（Reporter），业务线程只做一次 ``put_nowait``；
    - 清理线程每 5 秒扫一次空闲会话，负责"run 结束但没有显式收尾"的场景。
"""

from __future__ import annotations

import atexit
import threading
import time
from contextvars import Token
from typing import TYPE_CHECKING, Any

from ..logger import logger
from .context import TraceContext, bind as bind_ctx, from_config, reset as reset_ctx
from .contract import KIND_RUN, TraceData
from .policy import BudgetGuard, SamplingPolicy
from .reporter import Reporter
from .session import TraceSession, _DeadSpan
from .settings import TracingSettings
from .exporters import build_exporters

if TYPE_CHECKING:  # 仅类型检查，避免循环导入
    from .session import Span

_SWEEP_INTERVAL = 5.0
_STATS_LOG_INTERVAL = 300.0


class TracingCore:
    def __init__(self, settings: TracingSettings | None = None) -> None:
        self.settings = settings or TracingSettings()
        self.enabled = self.settings.active
        self.exporters = build_exporters(self.settings) if self.enabled else []
        if not self.exporters:
            # 配了名字但一个都没装配成功：退化为 noop，不报错
            self.enabled = False
        self.guard = BudgetGuard(self.settings)
        self.policy = SamplingPolicy(self.settings)
        self.reporter = (
            Reporter(self.exporters, self.settings, self.guard) if self.enabled else None
        )

        self._sessions: dict[str, TraceSession] = {}
        self._lock = threading.RLock()
        self._closed = False
        self._sweeper: threading.Thread | None = None
        self._last_stats_log = 0.0

        if self.enabled:
            logger.info(
                f"[tracing] 已启用：env={self.settings.env} "
                f"exporters={[e.name for e in self.exporters]} "
                f"rate={self.settings.TRACE_SAMPLE_RATE} "
                f"tail={self.settings.TRACE_TAIL_SAMPLING} "
                f"capture_io={self.settings.TRACE_CAPTURE_IO} "
                f"max_text={self.settings.TRACE_MAX_TEXT} "
                f"max_io_chars={self.settings.TRACE_MAX_IO_CHARS}"
            )
            self._start_sweeper()
            atexit.register(self.close)
        else:
            logger.debug("[tracing] 未配置 TRACE_EXPORTERS，追踪层为 noop")

    # ---- 会话 ----
    def session_for(self, ctx: TraceContext) -> TraceSession | None:
        if not self.enabled:
            return None
        with self._lock:
            session = self._sessions.get(ctx.key)
            if session is not None and not session.finished:
                return session

            head = self.policy.head(ctx)
            decision = self.guard.admit_trace(head)
            if not decision.sample and not self.settings.TRACE_TAIL_SAMPLING:
                return None

            session = TraceSession(
                ctx,
                self.settings,
                on_finish=self._on_trace,
                allow_span=self.guard.allow_span,
            )
            session.sampled = decision.sample
            session.sample_reason = decision.reason
            self._sessions[ctx.key] = session
            return session

    def _on_trace(self, session: TraceSession, trace: TraceData) -> None:
        """会话收尾回调：tail 判定 -> 上报或丢弃。"""
        try:
            decision = self.policy.tail(trace)
            if not decision.sample:
                logger.debug(
                    f"[tracing] 丢弃 trace {trace.trace_id[:8]} "
                    f"status={trace.status} reason={decision.reason}"
                )
                return
            trace.sampled = True
            trace.sample_reason = decision.reason
            if self.reporter is not None:
                self.reporter.submit(trace)
        except Exception as exc:  # pragma: no cover
            logger.warning(f"[tracing] 收尾处理失败（已忽略）：{exc}")
        finally:
            with self._lock:
                # 只移除自己：同一 key 可能已经开了新会话（run 重试/续跑）
                if self._sessions.get(trace.key) is session:
                    self._sessions.pop(trace.key, None)

    def finish(self, key: str, status: str | None = None) -> None:
        with self._lock:
            session = self._sessions.get(key)
        if session is None:
            return
        try:
            session.finish(status)
        except Exception as exc:  # pragma: no cover
            logger.warning(f"[tracing] 会话收尾失败（已忽略）：{exc}")

    # ---- span ----
    def span(
        self, name: str, kind: str, attributes: dict[str, Any] | None = None
    ) -> Span:
        if not self.enabled:
            return _DeadSpan()
        ctx = _current_or_anonymous()
        if ctx is None:
            return _DeadSpan()
        session = self.session_for(ctx)
        if session is None:
            return _DeadSpan()
        return session.start_span(name, kind, attributes)

    # ---- 清理线程 ----
    def _start_sweeper(self) -> None:
        def loop() -> None:
            while not self._closed:
                time.sleep(_SWEEP_INTERVAL)
                try:
                    self._sweep()
                except Exception as exc:  # pragma: no cover
                    logger.debug(f"[tracing] 清理线程异常（已忽略）：{exc}")

        self._sweeper = threading.Thread(target=loop, name="trace-sweeper", daemon=True)
        self._sweeper.start()

    def _sweep(self) -> None:
        timeout = self.settings.TRACE_IDLE_FLUSH_SECONDS
        with self._lock:
            candidates = list(self._sessions.values())
        for session in candidates:
            if session.can_finish_idle and session.idle_seconds >= timeout:
                session.finish()

        now = time.monotonic()
        if now - self._last_stats_log >= _STATS_LOG_INTERVAL:
            self._last_stats_log = now
            stats = self.stats()
            if stats["exported_traces"] or stats["dropped_traces"] or stats["failed_exports"]:
                logger.info(f"[tracing] 运行统计：{stats}")

    # ---- 生命周期 ----
    def flush(self, timeout: float | None = 5.0) -> bool:
        if self.reporter is None:
            return True
        return self.reporter.flush(timeout=timeout)

    def stats(self) -> dict[str, Any]:
        with self._lock:
            sessions = len(self._sessions)
        data: dict[str, Any] = {
            "enabled": self.enabled,
            "env": self.settings.env,
            "exporters": [exporter.name for exporter in self.exporters],
            "sample_rate": self.settings.TRACE_SAMPLE_RATE,
            "tail_sampling": self.settings.TRACE_TAIL_SAMPLING,
            "active_sessions": sessions,
            "queue_dropped": getattr(self.reporter, "dropped", 0),
        }
        data.update(self.guard.stats())
        return data

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        with self._lock:
            sessions = list(self._sessions.values())
        for session in sessions:
            try:
                session.finish()
            except Exception:
                pass
        if self.reporter is not None:
            self.reporter.close()


_CORE: TracingCore | None = None
_CORE_LOCK = threading.Lock()


def get_core() -> TracingCore:
    global _CORE
    if _CORE is None:
        with _CORE_LOCK:
            if _CORE is None:
                _CORE = TracingCore()
    return _CORE


def configure(settings: TracingSettings | None = None) -> TracingCore:
    """重建内核（测试/热更新用）：先关旧实例再换新。"""
    global _CORE
    with _CORE_LOCK:
        if _CORE is not None:
            try:
                _CORE.close()
            except Exception:
                pass
        _CORE = TracingCore(settings)
        return _CORE


def _current_or_anonymous() -> TraceContext | None:
    from .context import current

    return current()


def bind_config(config: Any, *, node: str = "", env: str = "dev") -> Token:
    """从 LangGraph config 绑定上下文，返回可用于 reset 的 token。"""
    ctx = from_config(config, node=node, env=env)
    return bind_ctx(ctx)


def reset_config(token: Token) -> None:
    reset_ctx(token)


__all__ = [
    "TracingCore",
    "configure",
    "get_core",
    "bind_config",
    "reset_config",
    "KIND_RUN",
]
