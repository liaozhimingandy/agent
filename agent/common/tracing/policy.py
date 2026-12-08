"""采样、额度与熔断：决定"这条 trace 要不要上报、报多少"。

三段判定，顺序固定：

    1. head（进 trace 时）
         dev 全量 → 强制标记（trace_force / priority=high）→ 生产比例采样
    2. 额度守卫（head 命中后）
         每分钟 span 数、每小时 trace 数、每日字节数；超限降级而不是报错
    3. tail（trace 收尾时）
         未命中 head 的 trace 仍然保留在内存缓冲里，若终态是 error / interrupted，
         则整条翻案上报 —— 这就是"异常与人工 interrupt 强制整条 trace"的实现方式

为什么不用 head-only：错误和 interrupt 是**事后**才知道的，head 阶段无法预判；
为什么不做全量 tail：那要求所有 trace 都完整缓冲，内存与序列化成本不可接受，
所以用 ``TRACE_TAIL_SAMPLING`` 控制（默认开，可按需关闭退化为纯 head 采样）。
"""

from __future__ import annotations

import random
import threading
import time
from dataclasses import dataclass
from typing import Callable

from .contract import Status, TraceData
from .context import HIGH_PRIORITY, TraceContext
from .settings import TracingSettings


@dataclass(frozen=True, slots=True)
class Decision:
    sample: bool
    reason: str


class SamplingPolicy:
    """head / tail 两段采样判定（纯函数，无状态，便于测试）。"""

    def __init__(self, settings: TracingSettings, rng: Callable[[], float] = random.random):
        self._settings = settings
        self._rng = rng

    def head(self, ctx: TraceContext) -> Decision:
        if ctx.force:
            return Decision(True, f"forced:{ctx.priority or 'flag'}")
        if ctx.priority == HIGH_PRIORITY:
            return Decision(True, "priority:high")
        if self._settings.env != "prod" and self._settings.TRACE_FULL_IN_DEV:
            return Decision(True, "dev:full")
        rate = self._settings.TRACE_SAMPLE_RATE
        if rate >= 1.0:
            return Decision(True, "ratio:1.0")
        if rate <= 0.0:
            return Decision(False, "ratio:0")
        return Decision(self._rng() < rate, f"ratio:{rate}")

    def tail(self, trace: TraceData) -> Decision:
        """收尾判定：head 未命中时，靠终态翻案。"""
        if trace.sampled:
            return Decision(True, trace.sample_reason)
        if not self._settings.TRACE_TAIL_SAMPLING:
            return Decision(False, trace.sample_reason or "not_sampled")
        if trace.status == Status.ERROR and self._settings.TRACE_FORCE_ON_ERROR:
            return Decision(True, "tail:error")
        if (
            trace.status == Status.INTERRUPTED
            and self._settings.TRACE_FORCE_ON_INTERRUPT
        ):
            return Decision(True, "tail:interrupt")
        if trace.forced:
            return Decision(True, "tail:forced")
        return Decision(False, trace.sample_reason or "not_sampled")


class BudgetGuard:
    """额度守卫 + 上报熔断（线程安全，全部 O(1)）。

    降级策略：
        - 每分钟 span 数超限 → 后续 span 不再记录（trace 变成部分上报）；
        - 每小时 trace 数 / 每日字节数超限 → 新 trace 直接丢弃；
        - 连续上报失败达阈值 → 熔断，冷却期内全部丢弃，冷却时间翻倍至上限；
          一次成功即复位。任何情况下都不向业务抛异常。
    """

    def __init__(self, settings: TracingSettings, clock: Callable[[], float] = time.monotonic):
        self._settings = settings
        self._clock = clock
        self._lock = threading.Lock()

        self._span_minute: tuple[int, int] = (-1, 0)
        self._trace_hour: tuple[int, int] = (-1, 0)
        self._byte_day: tuple[int, int] = (-1, 0)

        self._failures = 0
        self._open_until = 0.0
        self._cooldown = settings.TRACE_COOLDOWN_SECONDS

        self.dropped_traces = 0
        self.dropped_spans = 0
        self.exported_traces = 0
        self.exported_bytes = 0
        self.failed_exports = 0
        self.tripped = 0

    # ---- 熔断 ----
    def breaker_open(self) -> bool:
        with self._lock:
            return self._clock() < self._open_until

    def on_export_ok(self, size_bytes: int = 0) -> None:
        with self._lock:
            self._failures = 0
            self._cooldown = self._settings.TRACE_COOLDOWN_SECONDS
            self._open_until = 0.0
            self.exported_traces += 1
            self.exported_bytes += max(0, size_bytes)
            day = int(self._clock() // 86400)
            bucket, used = self._byte_day
            self._byte_day = (day, used + max(0, size_bytes)) if bucket == day else (day, max(0, size_bytes))

    def on_export_fail(self) -> None:
        with self._lock:
            self.failed_exports += 1
            self._failures += 1
            if self._failures >= self._settings.TRACE_FAILURE_THRESHOLD:
                self._open_until = self._clock() + self._cooldown
                self._cooldown = min(
                    self._cooldown * 2, self._settings.TRACE_MAX_COOLDOWN_SECONDS
                )
                self._failures = 0
                self.tripped += 1

    # ---- 额度 ----
    def admit_trace(self, decision: Decision) -> Decision:
        """head 判定之后再过一个额度闸门。"""
        if not decision.sample:
            return decision
        if self.breaker_open():
            with self._lock:
                self.dropped_traces += 1
            return Decision(False, "breaker:open")

        now = self._clock()
        hour = int(now // 3600)
        day = int(now // 86400)
        with self._lock:
            bucket, used = self._trace_hour
            if bucket != hour:
                self._trace_hour = (hour, 0)
                used = 0
            if used >= self._settings.TRACE_MAX_TRACES_PER_HOUR:
                self.dropped_traces += 1
                return Decision(False, "quota:traces_per_hour")
            self._trace_hour = (hour, used + 1)

            byte_bucket, byte_used = self._byte_day
            if byte_bucket != day:
                self._byte_day = (day, 0)
                byte_used = 0
            if byte_used >= self._settings.TRACE_MAX_BYTES_PER_DAY:
                self.dropped_traces += 1
                return Decision(False, "quota:bytes_per_day")
        return decision

    def allow_span(self) -> bool:
        """每分钟 span 预算；超限返回 False，调用方停止记录新 span。"""
        now = self._clock()
        minute = int(now // 60)
        with self._lock:
            bucket, used = self._span_minute
            if bucket != minute:
                self._span_minute = (minute, 0)
                used = 0
            if used >= self._settings.TRACE_MAX_SPANS_PER_MINUTE:
                self.dropped_spans += 1
                return False
            self._span_minute = (minute, used + 1)
            return True

    def stats(self) -> dict[str, object]:
        with self._lock:
            return {
                "breaker_open": self._clock() < self._open_until,
                "cooldown_seconds": round(self._cooldown, 1),
                "failed_exports": self.failed_exports,
                "tripped": self.tripped,
                "exported_traces": self.exported_traces,
                "exported_bytes": self.exported_bytes,
                "dropped_traces": self.dropped_traces,
                "dropped_spans": self.dropped_spans,
            }
