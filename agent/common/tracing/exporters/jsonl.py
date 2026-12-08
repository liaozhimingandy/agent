"""JSONL 归档适配器：每天一个文件，本机留一份与厂商无关的原始 trace。

这是**迁移保险**：LangSmith / Langfuse 的导出能力、字段保留策略、额度都不可控，
而换厂商时最难的不是代码而是历史数据。每天落一个 ``YYYY-MM-DD.jsonl``，
字段就是归一化后的 ``TraceData``，任何后端都能从它重新导入。

成本控制：
    - 只写已通过采样判定的 trace（丢弃的不落盘）；
    - 单文件按 ``max_file_bytes`` 滚动（``YYYY-MM-DD.1.jsonl``…），避免单文件无限增长；
    - 写入失败只记 warning，不影响上报与业务。
"""

from __future__ import annotations

import json
import threading
import time
from pathlib import Path
from typing import Any

from ...logger import logger
from .base import BaseExporter


class JsonlExporter(BaseExporter):
    name = "jsonl"

    def __init__(self, directory: Path, *, max_file_bytes: int = 256 * 1024 * 1024) -> None:
        self._dir = Path(directory)
        self._max_bytes = max_file_bytes
        self._lock = threading.Lock()
        self._handle = None
        self._handle_path: Path | None = None
        self._written = 0

    def send(self, payload: dict[str, Any]) -> None:
        line = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
        with self._lock:
            path = self._rotate_if_needed(len(line))
            if self._handle is None or self._handle_path != path:
                if self._handle is not None:
                    self._handle.close()
                self._dir.mkdir(parents=True, exist_ok=True)
                self._handle = path.open("a", encoding="utf-8")
                self._handle_path = path
                self._written = path.stat().st_size if path.exists() else 0
            self._handle.write(line + "\n")
            self._handle.flush()
            self._written += len(line) + 1

    def _rotate_if_needed(self, incoming: int) -> Path:
        day = time.strftime("%Y-%m-%d", time.localtime())
        base = self._dir / f"{day}.jsonl"
        if self._handle_path != base or self._written + incoming <= self._max_bytes:
            return base
        index = 1
        while True:
            candidate = self._dir / f"{day}.{index}.jsonl"
            size = candidate.stat().st_size if candidate.exists() else 0
            if size + incoming <= self._max_bytes:
                return candidate
            index += 1
            if index > 100:
                return base

    def flush(self, timeout: float | None = None) -> None:
        with self._lock:
            if self._handle is not None:
                try:
                    self._handle.flush()
                except Exception as exc:  # pragma: no cover
                    logger.warning(f"[tracing] jsonl flush 失败：{exc}")

    def close(self) -> None:
        with self._lock:
            if self._handle is not None:
                try:
                    self._handle.close()
                except Exception:
                    pass
                self._handle = None
                self._handle_path = None
