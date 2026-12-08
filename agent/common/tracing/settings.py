"""追踪配置：全部走 ``TRACE_*`` 环境变量，默认关闭。

设计原则：**默认不改变现有行为**。没有配 ``TRACE_EXPORTERS`` 时整个追踪层
是空实现（noop），既不建 session 也不缓冲数据，开销约为一次字典查询。
"""

from __future__ import annotations

import os
from pathlib import Path

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict

from ..settings import find_env_file

# agent/ 目录（与 common.settings.AGENT_DIR 一致），用于解析相对归档目录
AGENT_DIR = Path(__file__).resolve().parents[2]


def _env_file() -> str | None:
    return find_env_file(Path(__file__).resolve())


class TracingSettings(BaseSettings):
    """追踪层配置。字段名即环境变量名。"""

    model_config = SettingsConfigDict(
        env_file=_env_file(),
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # ---- 开关与后端 ----
    TRACE_ENABLED: bool = True
    # 逗号分隔，可多后端 fan-out：langsmith / jsonl / otel / noop
    TRACE_EXPORTERS: str = ""

    # ---- 环境与采样 ----
    # dev / prod；留空时按 ENV_MODE / APP_ENV 推断，非 production 视为 dev
    TRACE_ENV: str = ""
    TRACE_SAMPLE_RATE: float = Field(default=0.1, ge=0.0, le=1.0)
    TRACE_FULL_IN_DEV: bool = True
    TRACE_FORCE_ON_ERROR: bool = True
    TRACE_FORCE_ON_INTERRUPT: bool = True
    # 未命中采样时是否仍缓冲整条 trace（用于事后按 error/interrupt 翻案）
    TRACE_TAIL_SAMPLING: bool = True

    # ---- 内容捕获（默认捕获：脱敏 + 截断 + 预算，见 sanitize.sanitize_io）----
    # 关掉后 trace 里只留"键名 + 字符数 + sha256"，不再落提示词/回复原文。
    TRACE_CAPTURE_IO: bool = True
    TRACE_MAX_TEXT: int = Field(default=4000, gt=0)
    # 单条 span 的输入/输出总量预算（字符）；超预算按比例压缩字符串，键不丢
    TRACE_MAX_IO_CHARS: int = Field(default=16000, gt=0)
    TRACE_MAX_ATTRS: int = Field(default=64, gt=0)
    TRACE_MAX_SPANS_PER_TRACE: int = Field(default=256, gt=0)
    TRACE_IDLE_FLUSH_SECONDS: float = Field(default=60.0, gt=0)

    # ---- 额度与降级 ----
    TRACE_MAX_SPANS_PER_MINUTE: int = Field(default=6000, gt=0)
    TRACE_MAX_TRACES_PER_HOUR: int = Field(default=2000, gt=0)
    TRACE_MAX_BYTES_PER_DAY: int = Field(default=200 * 1024 * 1024, gt=0)
    TRACE_FAILURE_THRESHOLD: int = Field(default=5, gt=0)
    TRACE_COOLDOWN_SECONDS: float = Field(default=60.0, gt=0)
    TRACE_MAX_COOLDOWN_SECONDS: float = Field(default=900.0, gt=0)
    TRACE_QUEUE_SIZE: int = Field(default=1024, gt=0)

    # ---- 本地归档（迁移保险，默认开）----
    TRACE_ARCHIVE_DIR: str = "data/traces"

    # ---- LangSmith 适配器 ----
    LANGSMITH_API_KEY: str = ""
    LANGSMITH_ENDPOINT: str = "https://api.smith.langchain.com"
    LANGSMITH_PROJECT: str = "agent"
    # llm run 的 ls_provider：LangSmith 靠它 + ls_model_name 做模型识别与成本估算。
    # 我们统一走 OpenAI 兼容网关，模型名取 span 属性里的 llm.model。
    LANGSMITH_PROVIDER: str = "openai"

    # ---- OTel 适配器（Langfuse / Phoenix / 任意 OTLP）----
    TRACE_OTLP_ENDPOINT: str = ""
    TRACE_OTLP_HEADERS: str = ""

    @property
    def exporters(self) -> list[str]:
        return [item.strip().lower() for item in self.TRACE_EXPORTERS.split(",") if item.strip()]

    @property
    def env(self) -> str:
        """dev / prod。

        默认按 **prod** 处理（采样率生效），只有显式声明开发环境才全量上报 ——
        反过来默认 dev 会让线上忘记配 ENV_MODE 时全量上报，成本失控。
        """
        explicit = self.TRACE_ENV.strip().lower()
        if explicit:
            return "dev" if explicit in ("dev", "development", "local", "test") else "prod"
        raw = (os.getenv("ENV_MODE") or os.getenv("APP_ENV") or "").strip().lower()
        if raw in ("dev", "development", "local", "test"):
            return "dev"
        return "prod"

    @property
    def archive_dir(self) -> Path:
        path = Path(self.TRACE_ARCHIVE_DIR)
        return path if path.is_absolute() else AGENT_DIR / path

    @property
    def active(self) -> bool:
        """是否真的需要建 session（无 exporter 时整层退化 noop）。"""
        return self.TRACE_ENABLED and bool(self.exporters)
