"""音乐图运行配置：继承公共字段，补充音乐接口与产物目录配置。

只声明音乐生成图运行所需的环境变量。未找到 .env 时回退读取同级
music/ace-step-studio/backend/.env 复用原后端密钥；容器里完全依赖环境变量。
公共字段（LLM_* / AP_*）与 database_dsn 组装在 common.settings 统一维护。
"""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path

from pydantic_settings import SettingsConfigDict

from common.settings import BaseGraphSettings, find_env_file

ROOT_DIR = Path(__file__).resolve().parents[2]


def _find_env_file() -> str | None:
    """向上找最近的 .env；没有时回退原后端 .env（仅本地开发便利）。"""
    legacy = ROOT_DIR.parent / "music" / "ace-step-studio" / "backend" / ".env"
    return find_env_file(Path(__file__).resolve(), extra=(legacy,))


class GraphSettings(BaseGraphSettings):
    """音乐图运行配置（字段名即环境变量名，大小写不敏感）。"""

    model_config = SettingsConfigDict(
        env_file=_find_env_file(),
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # ---- 音乐生成（ACE-Step / ModelScope） ----
    MUSIC_API_BASE_URL: str = "https://api-inference.modelscope.cn"
    MUSIC_API_TOKEN: str = ""
    MUSIC_MODEL: str = "ACE-Step/acestep-v15-xl-sft"
    MUSIC_POLL_INTERVAL: int = 5
    MUSIC_TIMEOUT: int = 1800
    MUSIC_DOWNLOAD_TIMEOUT: float = 120.0
    MUSIC_STUDIO_MOCK: bool = False
    MUSIC_OUTPUT_DIR: str = "data/music/outputs"

    @property
    def output_dir(self) -> Path:
        """音频产物根目录；相对路径以 agent 工程根目录为基准。

        实际产物落在 output_dir/<thread_id>/<run_id>/music/ 下（见
        nodes._resolve_work_dir），容器内即
        /app/data/music/outputs/<thread_id>/<run_id>/music/；run_id 隔离同一
        thread 的多次执行，避免参数不同时撞 music_task.json 指纹检查。
        """
        path = Path(self.MUSIC_OUTPUT_DIR)
        return path if path.is_absolute() else ROOT_DIR / path


@lru_cache
def get_graph_settings() -> GraphSettings:
    """进程内单例。"""
    return GraphSettings()


def reload_graph_settings() -> GraphSettings:
    """清缓存后按当前环境变量重建（测试/热更新用）。"""
    get_graph_settings.cache_clear()
    return get_graph_settings()
