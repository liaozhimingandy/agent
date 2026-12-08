"""图包内置提示词加载器。

提示词随图包一起发布（prompts/），复制进 Aegra / LangGraph Server
时无需再带业务目录。目录结构：

    prompts/
    ├── outline/         生成大纲
    ├── outline_revise/  按人工意见修订大纲
    ├── draft/           生成母稿
    ├── multi_platform/  多平台改编
    └── check/           自动质检

健壮性要点：
    - 文件缺失抛带路径的 FileNotFoundError，不再静默返回空串；
    - render() 只替换 state 中存在的 {field}，模板里的其他花括号
      （如 JSON 示例、代码块）原样保留，不会触发 KeyError/IndexError；
    - 进程内缓存，热更新调试用 reload_prompt()。
"""

from __future__ import annotations

import re
from pathlib import Path

from .logger import logger

PROMPT_DIR = Path(__file__).resolve().parent / "prompts"
VALID_ROLES = ("system", "user")
_FIELD = re.compile(r"\{([A-Za-z_][A-Za-z0-9_]*)\}")

_CACHE: dict[tuple[str, str], str] = {}


def get_prompt(func: str, role: str = "user") -> str:
    """读取某功能的提示词原文。

    role 默认 system/user，也支持任意分节文件名（如 multi_platform/official.md），
    便于把一次长输出拆成多次短调用——推理模型会把 max_tokens 消耗在
    reasoning_content 上，单次要求 7 个平台的长 JSON 会直接返回空内容。

    文件缺失抛 FileNotFoundError（带完整路径），避免静默空串在 LLM 阶段
    才报"提示词为空"这种难定位的错误。
    """
    role = role or "user"
    key = (func, role)
    if key not in _CACHE:
        path = PROMPT_DIR / func / f"{role}.md"
        try:
            _CACHE[key] = path.read_text(encoding="utf-8").strip()
        except OSError as exc:
            raise FileNotFoundError(f"提示词文件缺失或不可读：{path}") from exc
    return _CACHE[key]


def render(func: str, state: dict, role: str = "user") -> str:
    """渲染 user 模板：只替换 state 中存在的 {field}，其余花括号原样保留。

    相比 str.format(**state)，这样模板里出现 JSON 示例 {'a': 1} 或中文说明里的
    '{变量}' 时不会崩溃；同时缺少的字段留空，交由下游 LLM/节点校验处理。
    """
    template = get_prompt(func, role)

    def repl(match: re.Match[str]) -> str:
        key = match.group(1)
        if key not in state:
            logger.debug(f"[prompt] 模板 {func}/{role} 引用了 state 中不存在的字段：{key}")
            return match.group(0)
        value = state[key]
        if isinstance(value, (list, dict)):
            import json

            return json.dumps(value, ensure_ascii=False)
        return str(value)

    return _FIELD.sub(repl, template)


def reload_prompt(func: str | None = None, role: str | None = None) -> None:
    """清缓存重新读盘：都不传全清，只传 func 清该功能全部分节，都传清一项。"""
    if func is None:
        _CACHE.clear()
        return
    if role is None:
        for key in [k for k in _CACHE if k[0] == func]:
            _CACHE.pop(key, None)
        return
    _CACHE.pop((func, role), None)


def list_prompts() -> dict[str, list[str]]:
    """盘点现有提示词：{"outline": ["system", "user"], ...}。"""
    out: dict[str, list[str]] = {}
    if not PROMPT_DIR.is_dir():
        return out
    for sub in sorted(PROMPT_DIR.iterdir()):
        if not sub.is_dir():
            continue
        roles = [r for r in VALID_ROLES if (sub / f"{r}.md").is_file()]
        if roles:
            out[sub.name] = roles
    return out
