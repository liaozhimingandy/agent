"""图包内置提示词加载器：沿用原后端的 Jinja2 模板，不改动模板正文。

目录结构（与原 backend/app/prompts 一致）：
    prompts/planning/{system,user}.md   歌曲策划
    prompts/lyrics/{system,user}.md     歌词创作
    prompts/polish/{system,user}.md     歌词润色 + 旋律设计
    prompts/music/{system,user}.md      ACE-Step 制作方案

user.md 使用 Jinja2 StrictUndefined：缺变量立即报错，避免静默产出残缺提示词。
system.md 原样读取（里面有大量 JSON Schema 示例，不参与渲染）。
"""

from __future__ import annotations

from pathlib import Path

from jinja2 import Environment, FileSystemLoader, StrictUndefined

from .logger import logger

PROMPT_DIR = Path(__file__).resolve().parent / "prompts"
_STAGE_DIRS = {"music_prompt": "music"}  # 阶段名 -> 模板目录名
_ENV = Environment(
    loader=FileSystemLoader(str(PROMPT_DIR)),
    undefined=StrictUndefined,
    autoescape=False,
    trim_blocks=True,
    lstrip_blocks=True,
)


def get_stage_prompt(stage: str, **variables: object) -> tuple[str, str]:
    """返回某阶段的 (system_prompt, user_prompt)，user 用 Jinja2 渲染。"""
    name = _STAGE_DIRS.get(stage, stage)
    system_path = PROMPT_DIR / name / "system.md"
    try:
        system = system_path.read_text(encoding="utf-8").strip()
    except OSError as exc:
        raise FileNotFoundError(f"提示词文件缺失：{system_path}") from exc
    try:
        user = _ENV.get_template(f"{name}/user.md").render(**variables).strip()
    except Exception as exc:
        logger.error(f"[prompt] 渲染 {name}/user.md 失败：{exc}")
        raise
    return system, user


def list_prompts() -> dict[str, list[str]]:
    """盘点现有提示词目录：{"planning": ["system", "user"], ...}。"""
    out: dict[str, list[str]] = {}
    if not PROMPT_DIR.is_dir():
        return out
    for sub in sorted(PROMPT_DIR.iterdir()):
        if not sub.is_dir():
            continue
        roles = [r for r in ("system", "user") if (sub / f"{r}.md").is_file()]
        if roles:
            out[sub.name] = roles
    return out
