"""上报前脱敏：敏感字段打码、长文本截断、原文摘要化。

三条硬规则：
    1. 键名命中敏感词（api_key / token / password / authorization / cookie…）直接打码，
       不看值长什么样；
    2. 值命中敏感模式（sk-xxx、Bearer、JWT、手机号、邮箱、身份证、银行卡）局部替换；
    3. 超长字符串截断到 ``TRACE_MAX_TEXT``，并标注被截断的长度。

默认 ``TRACE_CAPTURE_IO=false``：LLM 提示词与响应**不落原文**，只记长度 +
sha256 前 12 位。需要排障时再临时打开，且仍然走上面的脱敏。
"""

from __future__ import annotations

import hashlib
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
    """LLM 输入/输出统一处理：不捕获时只留摘要，捕获时脱敏 + 截断。"""
    if not text:
        return {"chars": 0}
    if not capture:
        return text_digest(text)
    return {"chars": len(text), "text": redact_text(text, max_len=max_text)}
