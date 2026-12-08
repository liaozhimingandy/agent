"""内置适配器集合。

每个适配器只做一件事：把与厂商无关的 ``TraceData`` 翻译成后端的调用。
新增后端 = 新增一个文件 + 在 ``build_exporters`` 里注册一个名字，
业务代码与图包不需要任何改动。
"""

from __future__ import annotations

from ...logger import logger
from ..settings import TracingSettings
from .base import BaseExporter
from .jsonl import JsonlExporter
from .noop import NoopExporter

__all__ = [
    "BaseExporter",
    "JsonlExporter",
    "NoopExporter",
    "build_exporters",
]


def build_exporters(settings: TracingSettings) -> list[BaseExporter]:
    """按 ``TRACE_EXPORTERS`` 装配适配器；不可用的直接跳过并记一条日志。

    单个后端初始化失败（例如 LangSmith 没配 key）不会影响其它后端，也不会
    让进程启动失败 —— 可观测性不该成为启动的单点故障。
    """
    exporters: list[BaseExporter] = []
    for name in settings.exporters:
        try:
            exporter = _create(name, settings)
        except Exception as exc:
            logger.warning(f"[tracing] 后端 {name} 初始化失败，已跳过：{exc}")
            continue
        if exporter is None:
            logger.warning(f"[tracing] 未知后端 {name}（可选：langsmith / jsonl / otel / noop）")
            continue
        exporters.append(exporter)
    return exporters


def _create(name: str, settings: TracingSettings) -> BaseExporter | None:
    if name == "noop":
        return NoopExporter()
    if name == "jsonl":
        return JsonlExporter(settings.archive_dir)
    if name == "langsmith":
        from .langsmith import LangSmithExporter

        return LangSmithExporter(
            api_key=settings.LANGSMITH_API_KEY,
            endpoint=settings.LANGSMITH_ENDPOINT,
            project=settings.LANGSMITH_PROJECT,
            provider=settings.LANGSMITH_PROVIDER,
        )
    if name == "otel":
        from .otel import OtelExporter

        return OtelExporter(
            endpoint=settings.TRACE_OTLP_ENDPOINT,
            headers=settings.TRACE_OTLP_HEADERS,
            service_name=f"agent-{settings.env}",
        )
    return None
