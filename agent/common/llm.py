"""公共 LLM 同步调用：懒加载 ChatOpenAI + system/user 消息 + 分层失败恢复。

两个图包原先各写了一套「构造客户端 -> 双消息 -> 重试 -> JSON 解析」的代码，
这里统一为 LLMInvoker。HTTP client、CA 证书策略、temperature 由各图包注入，
common 不持有任何图特有配置。

失败分三层处理（每层只做自己能解决的事，绝不原样重试确定性失败）：

    1. 传输层：429 / 408 / 5xx / 连接 / 超时 —— 指数退避 + **full jitter**，
       尊重服务端 ``Retry-After``，并受 ``retry_deadline`` 总时限约束；
       400/401/403/404/422 这类参数或鉴权错误立即抛，重试只会放大账单。

    2. 语义层：HTTP 200 但输出不可用。推理模型（如 aim-1）的 reasoning
       token 计入 max_tokens，长任务会把预算吃光、``finish_reason=length``
       且 ``content`` 为空 —— 原样重试必然复现，正确做法是**改参数重试**：
       关掉思考（``enable_thinking=false``）再来一次，把 16k 预算让给正文。

    3. 修复层：内容非空但 JSON 解析失败 —— 把错误与上次输出回灌给模型，
       要求只输出 JSON，最多一次（业界常见的 repair / self-heal turn）。

内层 openai SDK 的重试被显式关闭（``max_retries=0``）：本层已实现退避、
抖动与总时限，两层叠加会把最坏情况放大成 9 次请求，且 trace 里看不出真实
尝试次数。
"""

from __future__ import annotations

import json
import random
import re
import threading
import time
from dataclasses import dataclass
from typing import Any

import httpx2
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage

from .logger import logger
from .tracing import KIND_LLM, get_core, span
from .tracing.sanitize import io_payload, text_or_summary

_CODE_FENCE = re.compile(r"^```(?:json)?\s*|\s*```$", re.IGNORECASE)
_DECODER = json.JSONDecoder()

# 值得重试的 HTTP 状态：429 限流、408 超时、409 冲突、425 过早、5xx 服务端。
# 4xx 的其余状态（400 参数、401 鉴权、403 权限、404 模型不存在、422 校验）
# 重试不会改变结果，只会多花钱。
_TRANSIENT_STATUS = {408, 409, 425, 429}


class LLMTruncatedError(RuntimeError):
    """输出被 max_tokens 截断且无法再恢复（通常需要拆分任务或缩短输入）。"""


@dataclass(slots=True)
class _Diag:
    """一次响应的诊断信息：区分「空内容」到底为什么空。"""

    finish_reason: str
    input_tokens: int | None = None
    output_tokens: int | None = None
    reasoning_tokens: int | None = None

    @property
    def truncated(self) -> bool:
        return self.finish_reason == "length"

    @property
    def reasoning_ate_budget(self) -> bool:
        """思考确实占了输出预算 —— 关掉思考重试才有意义。"""
        return bool(self.reasoning_tokens) and self.truncated

    def describe(self) -> str:
        return (
            f"finish={self.finish_reason or '?'} "
            f"out={self.output_tokens} reasoning={self.reasoning_tokens} "
            f"in={self.input_tokens}"
        )


def make_http_client(
    *, verify: bool | str = True, read_timeout: float = 300.0
) -> httpx2.Client:
    """构造同步 HTTP 客户端；默认校验证书，connect/write/pool 有界。"""
    return httpx2.Client(
        verify=verify,
        timeout=httpx2.Timeout(
            connect=30.0,
            read=read_timeout,
            write=60.0,
            pool=30.0,
        ),
    )


def _extract_text(content: Any) -> str:
    """从 AIMessage.content 提取纯文本，兼容 str 与多模态 list 两种形态。"""
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        # 形如 [{"type": "text", "text": "..."}, ...]
        parts = []
        for block in content:
            if isinstance(block, str):
                parts.append(block)
            elif isinstance(block, dict) and block.get("type") == "text":
                parts.append(str(block.get("text") or ""))
        return "".join(parts)
    return str(content)


def parse_json_object(content: str, *, stage: str = "") -> dict[str, Any]:
    """解析模型输出为 JSON 对象，兼容 ```json 包裹与前置说明文字。

    先用 raw_decode 从首个 '{' 起解析完整对象（能正确处理嵌套与字符串里的括号），
    再逐步尝试后续的 '{'；所有失败统一抛带 stage 的 ValueError。
    """
    text = _CODE_FENCE.sub("", (content or "").strip()).strip()

    def fail() -> ValueError:
        return ValueError(f"模型返回内容不是合法 JSON（{stage}）：{text[:300]}")

    try:
        result = json.loads(text)
    except json.JSONDecodeError:
        result = None
        for idx, ch in enumerate(text):
            if ch != "{":
                continue
            try:
                candidate, _ = _DECODER.raw_decode(text[idx:])
            except json.JSONDecodeError:
                continue
            result = candidate
            break
        if result is None:
            raise fail()

    if not isinstance(result, dict):
        raise ValueError(f"模型返回 JSON 不是对象（{stage}）：{type(result).__name__}")
    return result


def _is_transient(exc: BaseException) -> bool:
    """判断是否值得重试：429 / 5xx / 连接 / 超时；4xx 参数/鉴权错误不重试。"""
    status = getattr(exc, "status_code", None)
    if isinstance(status, int):
        return status in _TRANSIENT_STATUS or 500 <= status < 600
    name = type(exc).__name__.lower()
    transient_hints = ("timeout", "connection", "ratelimit", "rate_limit", "unavailable")
    if any(hint in name for hint in transient_hints):
        return True
    # OpenAI SDK 的 APIConnectionError/APITimeoutError 等通常带上述名字；
    # 其余未知异常保守地不重试，避免把认证/参数错误放大成多次请求。
    return False


def _retry_after(exc: BaseException) -> float | None:
    """读取服务端 ``Retry-After``（秒）；HTTP-date 形式忽略，交给退避算法。"""
    response = getattr(exc, "response", None)
    headers = getattr(response, "headers", None)
    if headers is None:
        return None
    try:
        raw = headers.get("retry-after") or headers.get("Retry-After")
    except Exception:  # 某些 headers 实现取值会抛
        return None
    if not raw:
        return None
    try:
        seconds = float(str(raw).strip())
    except (TypeError, ValueError):
        return None
    return seconds if seconds >= 0 else None


def _retry_delay(
    exc: BaseException | None, attempt: int, *, base: float, cap: float
) -> float:
    """Full Jitter：``uniform(0, min(cap, base * 2**attempt))``。

    相比「指数退避 + 固定抖动」，full jitter 能把并发节点的重试彻底打散
    （article 一次并发 4 路、7 个平台字段），避免同一时刻再次打爆限流。
    服务端明确给了 ``Retry-After`` 时优先服从，但仍受 cap*2 约束。
    """
    if exc is not None:
        after = _retry_after(exc)
        if after is not None:
            return min(after, cap * 2)
    ceiling = min(cap, base * (2**attempt))
    return random.uniform(0, ceiling)


def _diagnose(response: Any) -> _Diag:
    """从 AIMessage 提取 finish_reason 与 token 用量（含 reasoning）。"""
    diag = _Diag(finish_reason="")
    usage = getattr(response, "usage_metadata", None) or {}
    if isinstance(usage, dict):
        diag.input_tokens = usage.get("input_tokens")
        diag.output_tokens = usage.get("output_tokens")
        details = usage.get("output_token_details") or {}
        if isinstance(details, dict):
            diag.reasoning_tokens = details.get("reasoning")
    meta = getattr(response, "response_metadata", None) or {}
    if isinstance(meta, dict):
        finish = meta.get("finish_reason")
        if finish:
            diag.finish_reason = str(finish)
        if diag.output_tokens is None:
            token_usage = meta.get("token_usage") or {}
            if isinstance(token_usage, dict):
                diag.output_tokens = token_usage.get("completion_tokens")
                diag.input_tokens = token_usage.get("prompt_tokens")
                # 部分网关把思考 token 单列在这里
                if diag.reasoning_tokens is None:
                    diag.reasoning_tokens = (
                        token_usage.get("completion_tokens_details", {}) or {}
                    ).get("reasoning_tokens")
    return diag


def _usage_attrs(response: Any, diag: _Diag | None = None) -> dict[str, Any]:
    """把诊断信息翻译成 trace 属性（适配器再翻成 usage_metadata）。"""
    diag = diag or _diagnose(response)
    attrs: dict[str, Any] = {}
    for value, target in (
        (diag.input_tokens, "llm.tokens.input"),
        (diag.output_tokens, "llm.tokens.output"),
        (diag.reasoning_tokens, "llm.tokens.reasoning"),
    ):
        if value is not None:
            attrs[target] = value
    if diag.input_tokens is not None or diag.output_tokens is not None:
        attrs["llm.tokens.total"] = (diag.input_tokens or 0) + (diag.output_tokens or 0)
    if diag.finish_reason:
        attrs["llm.finish_reason"] = diag.finish_reason
    meta = getattr(response, "response_metadata", None) or {}
    if isinstance(meta, dict) and meta.get("model_name"):
        attrs["llm.response.model"] = str(meta["model_name"])
    return attrs


def _trace_messages(
    messages: list[Any], capture: bool, max_text: int
) -> list[dict[str, Any]]:
    """按 LangSmith / OpenAI 兼容格式组装 LLM 输入。

    content 必须是**字符串**：一旦变成 dict，UI 的对话渲染与 Playground 就失效，
    所以关闭捕获时用 ``text_or_summary`` 的占位摘要而不是结构化摘要。
    """
    role_map = {"system": "system", "human": "user", "ai": "assistant"}
    payload: list[dict[str, Any]] = []
    for message in messages:
        text = _extract_text(getattr(message, "content", ""))
        payload.append(
            {
                "role": role_map.get(getattr(message, "type", ""), "user"),
                "content": text_or_summary(text, capture=capture, max_text=max_text),
            }
        )
    return payload


class LLMInvoker:
    """同步 LLM 调用器：构造轻量，首次 invoke 时才建模型客户端。"""

    def __init__(
        self,
        *,
        base_url: str,
        api_key: str,
        model: str,
        retries: int = 2,
        http_client: httpx2.Client | None = None,
        temperature: float = 0.7,
        read_timeout: float = 300.0,
        max_tokens: int = 16384,
        retry_deadline: float = 180.0,
        retry_base_delay: float = 1.0,
        retry_max_delay: float = 20.0,
        thinking_fallback: bool = True,
        json_repair: bool = True,
        hint: str = "请在 .env 或环境变量中设置后重试",
    ) -> None:
        self.base_url = base_url
        self.api_key = api_key
        self.model = model
        self.retries = max(0, int(retries))
        self.max_tokens = max(1, int(max_tokens))
        self.retry_deadline = max(1.0, float(retry_deadline))
        self.retry_base_delay = max(0.0, float(retry_base_delay))
        self.retry_max_delay = max(0.0, float(retry_max_delay))
        self.thinking_fallback = bool(thinking_fallback)
        self.json_repair = bool(json_repair)
        self.http_client = (
            http_client
            if http_client is not None
            else make_http_client(read_timeout=read_timeout)
        )
        self.default_temperature = temperature
        self.hint = hint
        self._llms: dict[tuple[float, bool], Any] = {}
        self._llm_lock = threading.Lock()

    def get_llm(self, temperature: float | None = None, *, thinking: bool = True):
        """按 (temperature, thinking) 懒加载并缓存 ChatOpenAI。

        不在共享实例上改 temperature / extra_body，避免并发节点互相污染配置。
        """
        temp = self.default_temperature if temperature is None else float(temperature)
        key = (temp, bool(thinking))
        with self._llm_lock:
            llm = self._llms.get(key)
            if llm is None:
                llm = self._make_llm(temp, thinking=thinking)
                self._llms[key] = llm
            return llm

    def _make_llm(self, temperature: float, *, thinking: bool = True):
        if not self.api_key:
            raise RuntimeError(f"LLM_API_KEY 未配置：{self.hint}")
        from langchain_openai import ChatOpenAI

        extra: dict[str, Any] = {}
        if not thinking:
            # vLLM / Qwen 系网关的关思考开关；实测 aim-1 生效（reasoning 归零）。
            # 网关若不认这个字段（400 invalid request），把 LLM_THINKING_FALLBACK=false。
            extra["extra_body"] = {"enable_thinking": False}

        return ChatOpenAI(
            base_url=self.base_url,
            api_key=self.api_key,
            model=self.model,
            http_client=self.http_client,
            temperature=temperature,
            # 必须显式给：网关默认输出上限约 1k token，长输出（多平台版本）会被
            # 静默截断，下游 JSON 解析直接失败。
            max_tokens=self.max_tokens,
            # 重试由本层统一负责（退避 + 抖动 + 总时限 + Retry-After），
            # 关掉 SDK 内层重试，避免 3x3 放大与 trace 失真。
            max_retries=0,
            **extra,
        )

    def invoke(
        self,
        system: str,
        user: str,
        temperature: float | None = None,
        *,
        require_complete: bool = True,
    ) -> str:
        """统一调用入口：system + user 双消息。

        ``require_complete=True``（默认）时，``finish_reason=length`` 也算失败 ——
        被截断的 JSON 解析必然报错，不如在 LLM 层就换成「关思考重试」。
        """
        if not user:
            raise ValueError("user 提示词为空，无法调用 LLM")
        messages: list[Any] = []
        if system:
            messages.append(SystemMessage(content=system))
        messages.append(HumanMessage(content=user))
        return self._invoke(
            messages, temperature=temperature, require_complete=require_complete
        )

    def _invoke(
        self,
        messages: list[Any],
        *,
        temperature: float | None = None,
        require_complete: bool = True,
    ) -> str:
        """真正的调用实现：三层恢复 + 单 span 记录全部尝试。

        整个重试过程包在**一个** ``llm.invoke`` span 里：重试是同一逻辑调用的
        内部细节，摊成多个 span 只会让 trace 变噪；每次尝试的原因用 event 记录，
        最终生效的 token 用量与 finish_reason 用属性记录。
        """
        settings = get_core().settings
        capture = settings.TRACE_CAPTURE_IO
        max_text = settings.TRACE_MAX_TEXT
        temperature_value = (
            self.default_temperature if temperature is None else float(temperature)
        )

        with span(
            "llm.invoke",
            kind=KIND_LLM,
            **{
                "llm.model": self.model,
                "llm.temperature": temperature_value,
                "llm.prompt.user": io_payload(
                    _extract_text(messages[-1].content), capture=capture, max_text=max_text
                ),
            },
        ) as trace_span:
            # 输入/输出按 LangSmith 官方消息格式落（inputs.messages / outputs.messages），
            # 这样 UI 能按对话渲染、能直接送 Playground 复跑；token 用量等指标仍走属性，
            # 由适配器翻译成 usage_metadata（属性与 IO 分离见 contract.py 的说明）。
            trace_span.set_inputs(
                {"messages": _trace_messages(messages, capture, max_text)}
            )

            deadline = time.monotonic() + self.retry_deadline
            thinking = True
            transport_failures = 0
            calls = 0
            last_error: str = ""

            while True:
                calls += 1
                try:
                    response = self.get_llm(
                        temperature, thinking=thinking
                    ).invoke(messages)
                except Exception as exc:
                    last_error = type(exc).__name__
                    if not _is_transient(exc) or transport_failures >= self.retries:
                        trace_span.set_attribute("llm.calls", calls)
                        raise
                    delay = _retry_delay(
                        exc,
                        transport_failures,
                        base=self.retry_base_delay,
                        cap=self.retry_max_delay,
                    )
                    if time.monotonic() + delay > deadline:
                        logger.warning(
                            f"[llm] 重试总时限 {self.retry_deadline:.0f}s 已到，放弃重试：{exc}"
                        )
                        trace_span.set_attribute("llm.calls", calls)
                        raise
                    transport_failures += 1
                    trace_span.add_event(
                        "retry",
                        attempt=transport_failures,
                        reason="transport",
                        error=type(exc).__name__,
                        delay=round(delay, 2),
                    )
                    logger.warning(
                        f"[llm] 瞬态错误，{delay:.1f}s 后重试 "
                        f"{transport_failures}/{self.retries}：{exc}"
                    )
                    time.sleep(delay)
                    continue

                diag = _diagnose(response)
                content = _extract_text(response.content)
                trace_span.set_attribute("llm.calls", calls)
                trace_span.set_attributes(_usage_attrs(response, diag))

                usable = bool(content.strip()) and not (
                    require_complete and diag.truncated
                )
                if usable:
                    trace_span.set_attribute("llm.attempts", calls)
                    trace_span.set_attribute("llm.response", io_payload(
                        content, capture=capture, max_text=max_text
                    ))
                    trace_span.set_outputs(
                        {
                            "messages": [
                                {
                                    "role": "assistant",
                                    "content": text_or_summary(
                                        content, capture=capture, max_text=max_text
                                    ),
                                }
                            ]
                        }
                    )
                    return content

                # ---- 语义层：200 但输出不可用 ----
                if diag.reasoning_ate_budget and thinking and self.thinking_fallback:
                    # 推理吃光预算：关掉思考再试一次（改参数，不是原样重试）
                    thinking = False
                    trace_span.add_event("thinking_fallback", diag=diag.describe())
                    logger.warning(
                        f"[llm] 输出被推理占满（{diag.describe()}），"
                        f"关闭思考重试（max_tokens={self.max_tokens}）"
                    )
                    continue

                if diag.truncated:
                    trace_span.set_attribute("llm.calls", calls)
                    raise LLMTruncatedError(
                        f"模型输出被 max_tokens 截断且无法恢复（{diag.describe()}，"
                        f"max_tokens={self.max_tokens}）；"
                        "请拆分任务、缩短输入，或调低该阶段的输出要求"
                    )

                if content.strip():
                    # require_complete=False 且内容非空时上面已返回；这里属防御
                    return content

                # 空内容但 finish_reason 不是 length：网关抖动 / 空响应，按瞬态处理
                if transport_failures >= self.retries:
                    trace_span.set_attribute("llm.calls", calls)
                    raise ValueError(
                        f"模型返回空内容（{diag.describe()}，已尝试 {calls} 次）"
                    )
                delay = _retry_delay(
                    None,
                    transport_failures,
                    base=self.retry_base_delay,
                    cap=self.retry_max_delay,
                )
                if time.monotonic() + delay > deadline:
                    trace_span.set_attribute("llm.calls", calls)
                    raise ValueError(
                        f"模型返回空内容且重试总时限已到（{diag.describe()}）"
                    )
                transport_failures += 1
                trace_span.add_event(
                    "retry",
                    attempt=transport_failures,
                    reason="empty_content",
                    diag=diag.describe(),
                    delay=round(delay, 2),
                )
                logger.warning(
                    f"[llm] 空响应（{diag.describe()}），{delay:.1f}s 后重试 "
                    f"{transport_failures}/{self.retries}（上次错误：{last_error or '-'}）"
                )
                time.sleep(delay)

    def invoke_json(
        self, system: str, user: str, *, stage: str = "", temperature: float | None = None
    ) -> dict[str, Any]:
        """调用 LLM 并解析为 JSON 对象；解析失败时带错误回灌一次（repair）。

        报错信息带阶段名，便于定位。
        """
        content = self.invoke(system, user, temperature=temperature)
        try:
            return parse_json_object(content, stage=stage)
        except ValueError as exc:
            if not self.json_repair:
                raise
            logger.warning(f"[llm] JSON 解析失败，回灌修复一次（{stage}）：{exc}")
            return self._repair_json(
                system, user, content, stage=stage, temperature=temperature
            )

    def _repair_json(
        self,
        system: str,
        user: str,
        broken: str,
        *,
        stage: str,
        temperature: float | None,
    ) -> dict[str, Any]:
        """把上次输出与解析错误回灌，要求模型只输出 JSON（一次机会）。

        业界常见做法（LangChain ``OutputFixingParser``、Instructor 的校验回灌）：
        比原样重试有效得多，因为错误信息本身给了模型修正方向。
        """
        correction = (
            "你上一条回复无法被解析为 JSON 对象。请重新输出**一个**合法的 JSON 对象：\n"
            "- 不要 markdown 代码块、不要任何解释文字；\n"
            "- 字符串内的换行必须转义为 \\n，不要出现裸换行；\n"
            "- 不要截断，宁可精简字段内容也要保证括号闭合。\n\n"
            f"上一次回复（供参考，可能被截断）：\n{broken[:2000]}"
        )
        messages: list[Any] = []
        if system:
            messages.append(SystemMessage(content=system))
        messages.append(HumanMessage(content=user))
        messages.append(AIMessage(content=broken))
        messages.append(HumanMessage(content=correction))
        content = self._invoke(messages, temperature=temperature)
        return parse_json_object(content, stage=f"{stage}:repair")


__all__ = [
    "LLMInvoker",
    "LLMTruncatedError",
    "make_http_client",
    "parse_json_object",
]
