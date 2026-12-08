"""上报前脱敏：敏感字段打码、长文本截断、原文摘要化。

三条硬规则：
    1. 键名命中敏感词（api_key / token / password / authorization / cookie…）直接打码，
       不看值长什么样；
    2. 值命中敏感模式（sk-xxx、Bearer、JWT、手机号、邮箱、身份证、银行卡）局部替换；
    3. 超长字符串截断到 ``TRACE_MAX_TEXT``，并标注被截断的长度。

关于输入/输出（IO）采集：
    ``TRACE_CAPTURE_IO=true``（默认）时按上面的规则脱敏后落原文，单条 span 的 IO
    还受 ``TRACE_MAX_IO_CHARS`` 总量预算约束（超预算按比例压缩每个字符串，键不丢）；
    关闭时**不落原文**，只落"键名 + 字符数 + sha256 前缀"，保证 trace 里仍能看出
    "这个节点收到了什么形状的输入"，而不是一片空白。
"""

from __future__ import annotations

import hashlib
import json
import re
from typing import Any

# 键名黑名单：命中即整值打码。
# 用「分隔符边界」而不是裸子串匹配：``llm.tokens.total`` 这类用量指标必须保留，
# 否则成本分析就瞎了；真正的敏感键通常长成 ``api_key`` / ``access_token`` /
# ``db.password`` 这种带边界的形态。
_SENSITIVE_KEY = re.compile(
    r"(^|[._\-])(api[_-]?key|access[_-]?key|secret|token|password|passwd|pwd|"
    r"authorization|auth[_-]?header|cookie|set-cookie|session[_-]?id|"
    r"private[_-]?key|credential|signature|dsn)($|[._\-])",
    re.IGNORECASE,
)

# 值模式：命中即局部替换，保留上下文便于排查
_VALUE_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"\bsk-[A-Za-z0-9_\-]{8,}"), "[redacted:key]"),
    (re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._\-]{8,}"), "Bearer [redacted]"),
    (re.compile(r"\beyJ[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]{10,}"), "[redacted:jwt]"),
    (re.compile(r"(?<!\d)1[3-9]\d{9}(?!\d)"), "[redacted:phone]"),
    (re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]{2,}"), "[redacted:email]"),
    (re.compile(r"(?<!\d)\d{17}[\dXx](?!\d)"), "[redacted:id]"),
    (re.compile(r"(?<!\d)\d{16,19}(?!\d)"), "[redacted:card]"),
)

REDACTED = "[redacted]"


def redact_text(text: str, *, max_len: int | None = None) -> str:
    """对文本做敏感模式替换，并按需截断。"""
    out = text
    for pattern, replacement in _VALUE_PATTERNS:
        out = pattern.sub(replacement, out)
    if max_len is not None and len(out) > max_len:
        out = out[:max_len] + f"…[+{len(out) - max_len} chars]"
    return out


def text_digest(text: str) -> dict[str, Any]:
    """不落原文时记录的摘要：长度 + 哈希前缀，足够判断"两次调用是否同一输入"。"""
    data = text.encode("utf-8", errors="ignore")
    return {"chars": len(text), "sha256": hashlib.sha256(data).hexdigest()[:12]}


def sanitize(value: Any, *, max_text: int = 2000, depth: int = 0) -> Any:
    """递归脱敏；深度与容器大小都有上限，避免大 state 拖慢主流程。"""
    if depth > 4:
        return "[truncated:depth]"
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, str):
        return redact_text(value, max_len=max_text)
    if isinstance(value, bytes):
        return f"[bytes:{len(value)}]"
    if isinstance(value, dict):
        out: dict[str, Any] = {}
        for index, (key, item) in enumerate(value.items()):
            if index >= 32:
                out["…"] = f"[+{len(value) - 32} keys]"
                break
            key_str = str(key)
            if _SENSITIVE_KEY.search(key_str):
                out[key_str] = REDACTED
            else:
                out[key_str] = sanitize(item, max_text=max_text, depth=depth + 1)
        return out
    if isinstance(value, (list, tuple, set)):
        items = list(value)
        head = [
            sanitize(item, max_text=max_text, depth=depth + 1) for item in items[:16]
        ]
        if len(items) > 16:
            head.append(f"[+{len(items) - 16} items]")
        return head
    return redact_text(str(value), max_len=max_text)


def sanitize_attrs(attrs: dict[str, Any] | None, *, max_text: int = 2000) -> dict[str, Any]:
    """span 属性脱敏入口（属性名同样受黑名单约束）。"""
    if not attrs:
        return {}
    return sanitize(attrs, max_text=max_text)  # type: ignore[return-value]


def io_payload(text: str, *, capture: bool, max_text: int = 2000) -> dict[str, Any]:
    """LLM 输入/输出统一处理：不捕获时只留摘要，捕获时脱敏 + 截断。

    用于 **span 属性**（``llm.prompt.user`` 之类）：属性是扁平键值，放 dict 摘要
    更合适；真正给 LangSmith 看的输入输出走 ``sanitize_io``。
    """
    if not text:
        return {"chars": 0}
    if not capture:
        return text_digest(text)
    return {"chars": len(text), "text": redact_text(text, max_len=max_text)}


def text_or_summary(text: str, *, capture: bool, max_text: int = 2000) -> str:
    """把一段提示词/回复变成**字符串**。

    与 ``io_payload`` 的区别：这里必须保持字符串类型，因为消息体
    （``{"role": "user", "content": ...}``）的 content 一旦变成 dict，LangSmith /
    Langfuse 的消息渲染就失效了。关闭捕获时用占位摘要而不是空串，
    这样 UI 里仍能看出"内容有多长、两次调用是否同一输入"。
    """
    if not text:
        return ""
    if capture:
        return redact_text(text, max_len=max_text)
    digest = text_digest(text)
    return f"[not captured] {digest['chars']} chars sha256:{digest['sha256']}"


# 关闭捕获 / 超预算时，IO 里保留的摘要键名
IO_SUMMARY_KEY = "_io"
_IO_TRIM_MARK = "…[io trimmed]"


def sanitize_io(
    value: Any,
    *,
    capture: bool,
    max_text: int = 2000,
    max_chars: int = 8000,
) -> dict[str, Any] | None:
    """span 输入/输出的唯一入口：脱敏 + 截断 + 总量预算。

    返回值一定是 dict（各家后端都按 map 处理），``None`` 表示"这条 span 没有 IO"。
    """
    if value is None:
        return None
    payload = value if isinstance(value, dict) else {"value": value}
    if not payload:
        return None
    if not capture:
        return {IO_SUMMARY_KEY: _io_summary(payload)}
    data = sanitize(payload, max_text=max_text)
    return _fit_budget(data, max_chars)


def _io_summary(payload: dict[str, Any]) -> dict[str, Any]:
    """不落原文时的摘要：形状 + 体量 + 指纹，足够判断"是不是同一份输入"。"""
    text = dump_json(payload)
    return {
        "captured": False,
        "keys": [str(key) for key in list(payload)[:32]],
        "chars": len(text),
        "sha256": hashlib.sha256(text.encode("utf-8", errors="ignore")).hexdigest()[:12],
    }


def dump_json(value: Any) -> str:
    """宽松 JSON 序列化：任何不可序列化对象退化为 ``str``，绝不抛异常。"""
    try:
        return json.dumps(value, ensure_ascii=False, default=str)
    except Exception:  # pragma: no cover - 环形引用等极端情况
        return str(value)


def _fit_budget(data: Any, max_chars: int) -> Any:
    """把超预算的 IO 压到预算内：**保留全部键**，按比例缩短字符串。"""
    size = len(dump_json(data))
    if size <= max_chars:
        return data
    shrunk = _shrink(data, max_chars / size)
    if len(dump_json(shrunk)) <= max_chars:
        return shrunk
    # 键多值短的极端形态：按比例压也压不下来，退化为摘要（至少保留结构）
    return {
        IO_SUMMARY_KEY: {
            "captured": True,
            "trimmed": True,
            "chars": size,
            "keys": [str(key) for key in list(data)[:32]] if isinstance(data, dict) else [],
        }
    }


def _shrink(value: Any, ratio: float, depth: int = 0) -> Any:
    if depth > 4:
        return "[truncated:depth]"
    if isinstance(value, str):
        limit = max(48, int(len(value) * ratio))
        return value if len(value) <= limit else value[:limit] + _IO_TRIM_MARK
    if isinstance(value, dict):
        return {key: _shrink(item, ratio, depth + 1) for key, item in value.items()}
    if isinstance(value, list):
        return [_shrink(item, ratio, depth + 1) for item in value]
    return value
