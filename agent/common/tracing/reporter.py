"""异步上报器：有界队列 + 单后台线程，绝不阻塞 Agent 执行。

关键约定：
    - ``submit`` 永不阻塞、永不抛异常；队列满直接丢弃并计数（丢弃优于拖慢业务）；
    - 适配器抛出的任何异常都在后台线程里被吞掉并计入熔断器，业务线程无感；
    - ``flush`` 只在进程退出 / 测试里用，带超时，超时也算成功返回。
"""

from __future__ import annotations

import atexit
import queue
import threading
import time
from typing import Iterable

from ..logger import logger
from .contract import Exporter, TraceData
from .policy import BudgetGuard
from .settings import TracingSettings

_STOP = object()


def estimate_bytes(trace: TraceData) -> int:
    """粗估上报体积，用于每日字节额度；不序列化，避免占用后台线程太多 CPU。

    IO 是体积的主要来源（单条 span 上限 ``TRACE_MAX_IO_CHARS``），必须计入，
    否则额度形同虚设。
    """
    size = 256
    for payload in (trace.inputs, trace.outputs):
        if payload:
            size += len(str(payload))
    for span in trace.spans:
        size += 128 + len(span.name)
        for key, value in span.attributes.items():
            size += len(str(key)) + len(str(value))
        for payload in (span.inputs, span.outputs):
            if payload:
                size += len(str(payload))
        for event in span.events:
            size += 64 + len(str(event.get("attrs")))
    return size


class Reporter:
    def __init__(
        self,
        exporters: Iterable[Exporter],
        settings: TracingSettings,
        guard: BudgetGuard,
    ) -> None:
        self._exporters = list(exporters)
        self._settings = settings
        self._guard = guard
        self._queue: queue.Queue = queue.Queue(maxsize=settings.TRACE_QUEUE_SIZE)
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()
        self._stopping = False
        self._warned = 0.0
        self.dropped = 0

    # ---- 生命周期 ----
    def _ensure_thread(self) -> None:
        if self._thread is not None or not self._exporters:
            return
        with self._lock:
            if self._thread is None:
                self._thread = threading.Thread(
                    target=self._run, name="trace-reporter", daemon=True
                )
                self._thread.start()
                atexit.register(self.close)

    def submit(self, trace: TraceData) -> bool:
        """入队；满队列时丢弃（返回 False），调用方无需处理。"""
        self._ensure_thread()
        if self._thread is None or self._stopping:
            return False
        try:
            self._queue.put_nowait(trace)
            return True
        except queue.Full:
            self.dropped += 1
            if self.dropped % 100 == 1:
                logger.warning(
                    f"[tracing] 上报队列已满（{self._settings.TRACE_QUEUE_SIZE}），"
                    f"累计丢弃 {self.dropped} 条 trace；检查后端可用性或调小采样率"
                )
            return False

    def _run(self) -> None:
        while True:
            item = self._queue.get()
            try:
                if item is _STOP:
                    return
                self._export(item)
            except Exception as exc:  # pragma: no cover - 后台线程最后一道防线
                logger.warning(f"[tracing] 上报线程异常（已忽略）：{exc}")
            finally:
                self._queue.task_done()

    def _export(self, trace: TraceData) -> None:
        size = estimate_bytes(trace)
        ok = False
        for exporter in self._exporters:
            try:
                exporter.export(trace)
                ok = True
            except Exception as exc:
                self._guard.on_export_fail()
                self._log_failure(exporter, exc)
        if ok:
            self._guard.on_export_ok(size)

    def _log_failure(self, exporter: Exporter, exc: Exception) -> None:
        """失败日志限流：同一后端 60 秒最多一条，避免刷爆日志。"""
        now = time.monotonic()
        if now - self._warned < 60:
            return
        self._warned = now
        logger.warning(
            f"[tracing] 后端 {exporter.name} 上报失败（不影响主流程）："
            f"{type(exc).__name__}: {exc}"
        )

    def flush(self, timeout: float | None = 5.0) -> bool:
        if self._thread is None:
            return True
        deadline = None if timeout is None else time.monotonic() + timeout
        while True:
            if self._queue.unfinished_tasks == 0:
                break
            if deadline is not None and time.monotonic() > deadline:
                return False
            time.sleep(0.01)
        for exporter in self._exporters:
            try:
                exporter.flush(timeout=timeout)
            except Exception:
                pass
        return True

    def close(self) -> None:
        if self._thread is None or self._stopping:
            return
        self._stopping = True
        try:
            self.flush(timeout=3.0)
            self._queue.put_nowait(_STOP)
        except Exception:
            pass
        for exporter in self._exporters:
            try:
                exporter.close()
            except Exception:
                pass
