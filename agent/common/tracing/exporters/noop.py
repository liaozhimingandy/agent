"""Noop 适配器：用于"只想看统计、不想真上报"的排查场景。"""

from __future__ import annotations

from typing import Any

from .base import BaseExporter


class NoopExporter(BaseExporter):
    name = "noop"

    def send(self, payload: dict[str, Any]) -> None:
        return None
