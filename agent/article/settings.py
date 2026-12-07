"""文章图运行配置：继承公共字段，只声明本图的 .env 查找策略。

图包可整体复制进 Aegra / LangGraph Server 运行时，不依赖业务侧 Settings。
公共字段（LLM_* / AP_*）与 database_dsn 组装在 common.settings 统一维护。
"""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path

from pydantic_settings import SettingsConfigDict

from common.settings import BaseGraphSettings, find_env_file


def _find_env_file() -> str | None:
    """向上找最近的 .env；容器里没有则返回 None，完全依赖环境变量。"""
    return find_env_file(Path(__file__).resolve())


class GraphSettings(BaseGraphSettings):
    """图运行配置（字段名即环境变量名，大小写不敏感）。"""

    model_config = SettingsConfigDict(
        env_file=_find_env_file(),
        env_file_encoding="utf-8",
        extra="ignore",
    )


@lru_cache
def get_graph_settings() -> GraphSettings:
    """进程内单例，与业务 Settings 相互独立。"""
    return GraphSettings()


def reload_graph_settings() -> GraphSettings:
    """清缓存后按当前环境变量重建（测试/热更新用）。"""
    get_graph_settings.cache_clear()
    return get_graph_settings()
