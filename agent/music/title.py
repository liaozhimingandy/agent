"""歌曲标题的规范化与一致性校验（唯一权威实现）。

设计要点：
    - ``normalize_title`` 只做**格式归一**：Unicode NFKC（全角/半角、兼容字符、
      ligature、Kelvin 符号等）、首尾空白、成对的外层包装标点（《》、「」、
      『』、""、''、() 等）。**不做模糊匹配、不做子串/相似度比较**。
    - 校验只比较规范化结果；只有规范化后仍不同才算真实修改。
    - 真实修改/缺失抛 ``TitleMismatchError``，带上 expected/actual 的原始值与
      规范化值以及节点名，便于从日志直接定位。

为什么要规范化而不是直接比字符串：LLM 输出常把标题写成 ``《南城恋意》`` 或
``「南城恋意」``，与上游的 ``南城恋意`` 指向同一首歌，直接比较会误报并把
整条工作流打断。规范化只消掉"壳"，不会把 ``南城恋意（完整版）`` 这类真实
变化放过去。
"""

from __future__ import annotations

import unicodedata
from dataclasses import dataclass
from typing import Any, Literal

from .logger import logger

# 成对的外层包装标点。NFKC 之后全角 ()、[]、""、'' 已折成半角，这里只列
# NFKC 不处理的中文/弯引号类，以及需要按对剥离的半角括号。
_WRAPPER_PAIRS: tuple[tuple[str, str], ...] = (
    ("《", "》"),
    ("〈", "〉"),
    ("「", "」"),
    ("『", "』"),
    ("【", "】"),
    ("〖", "〗"),
    ("〔", "〕"),
    ("⟪", "⟫"),
    ("⟨", "⟩"),
    ("(", ")"),
    ("[", "]"),
    ("{", "}"),
    ("“", "”"),
    ("‘", "’"),
    ("«", "»"),
    ("‹", "›"),
    ("\"", "\""),
    ("'", "'"),
    ("`", "`"),
)

Status = Literal["exact", "format_only", "changed", "missing"]


def normalize_title(value: Any) -> str:
    """把标题归一到可比较形式；非字符串按空处理（不做 str() 隐式转换）。"""
    if value is None or not isinstance(value, (str, int, float)):
        return ""
    text = unicodedata.normalize("NFKC", str(value)).strip()
    # 可能嵌套多层，例如 "「《南城恋意》」"
    while len(text) >= 2:
        head, tail = text[0], text[-1]
        stripped = False
        for opening, closing in _WRAPPER_PAIRS:
            if head == opening and tail == closing:
                text = text[1:-1].strip()
                stripped = True
                break
        if not stripped:
            break
    return text


@dataclass(frozen=True, slots=True)
class TitleCheck:
    """一次标题比对的结果。``status`` 四种互斥取值见 Status。"""

    status: Status
    canonical: str
    expected_title: str
    actual_title: str
    normalized_expected: str
    normalized_actual: str

    @property
    def ok(self) -> bool:
        return self.status in ("exact", "format_only")


class TitleMismatchError(ValueError):
    """标题缺失或内容被真实修改；字段结构化，便于日志检索与排障。"""

    def __init__(
        self,
        node: str,
        expected_title: str,
        actual_title: str,
        normalized_expected: str,
        normalized_actual: str,
        status: Status,
    ) -> None:
        self.node = node
        self.expected_title = expected_title
        self.actual_title = actual_title
        self.normalized_expected = normalized_expected
        self.normalized_actual = normalized_actual
        self.status = status
        reason = "标题缺失或为空" if status == "missing" else "模型修改了歌曲标题"
        super().__init__(
            f"[{node}] {reason}："
            f"expected_title={expected_title!r}, actual_title={actual_title!r}, "
            f"normalized_expected={normalized_expected!r}, "
            f"normalized_actual={normalized_actual!r}, node={node}"
        )


def canonical_title(state: dict[str, Any]) -> str:
    """取权威标题：``state.title`` 优先，缺省时回退 planning 的推断标题。

    ``state.title`` 由初始业务输入确定；planning 节点在没有用户标题时把它
    回填一次，此后所有节点只读。回退分支是为了兼容历史 checkpoint（那时
    planning 还没回填 state.title）。
    """
    direct = normalize_title(state.get("title"))
    if direct:
        return direct
    try:
        value = (state.get("planning") or {})["creation_spec"]["basic"]["title"]["value"]
    except (KeyError, TypeError):
        return ""
    return normalize_title(value)


def check_title(
    expected: str, actual: Any, *, node: str, source: str = ""
) -> TitleCheck:
    """比对标题并按需记录"仅格式差异"，真实修改/缺失抛错。

    成功时返回 ``TitleCheck``，调用方应把 ``expected``（权威值）写回自己的
    输出，避免格式差异沿工作流传播并在下游再次误报。
    """
    normalized_expected = normalize_title(expected)
    normalized_actual = normalize_title(actual)
    raw_expected = "" if expected is None else str(expected)
    raw_actual = "" if actual is None else str(actual)

    if not normalized_expected or not normalized_actual:
        status: Status = "missing"
    elif normalized_expected == normalized_actual:
        status = "exact" if raw_expected == raw_actual else "format_only"
    else:
        status = "changed"

    result = TitleCheck(
        status=status,
        canonical=normalized_expected,
        expected_title=raw_expected,
        actual_title=raw_actual,
        normalized_expected=normalized_expected,
        normalized_actual=normalized_actual,
    )

    if status == "format_only":
        logger.info(
            f"[title:{node}] 标题仅格式差异（{source or 'model'}），"
            f"以权威标题为准：{normalized_expected!r} "
            f"(actual={raw_actual!r})"
        )
    elif status == "exact":
        logger.debug(f"[title:{node}] 标题一致：{normalized_expected!r}")
    elif status == "changed":
        logger.warning(
            f"[title:{node}] 标题内容被修改：{normalized_expected!r} -> "
            f"{normalized_actual!r}"
        )
    else:
        logger.error(f"[title:{node}] 标题缺失：expected={raw_expected!r} actual={raw_actual!r}")

    if not result.ok:
        raise TitleMismatchError(
            node=node,
            expected_title=raw_expected,
            actual_title=raw_actual,
            normalized_expected=normalized_expected,
            normalized_actual=normalized_actual,
            status=status,
        )
    return result


__all__ = [
    "TitleCheck",
    "TitleMismatchError",
    "canonical_title",
    "check_title",
    "normalize_title",
]
