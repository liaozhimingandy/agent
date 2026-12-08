"""公共 LLM 同步调用：懒加载 ChatOpenAI + system/user 消息 + 失败重试。

两个图包原先各写了一套「构造客户端 -> 双消息 -> 重试 -> JSON 解析」的代码，
这里统一为 LLMInvoker。HTTP client、CA 证书策略、temperature 由各图包注入，
common 不持有任何图特有配置。

健壮性要点：
    - temperature 真正生效（per-call bind，不修改共享实例）；
    - 只对瞬态错误重试（429 / 5xx / 连接超时），指数退避 + 抖动；
    - 读超时有限（默认 300s），避免工作线程永久挂起；
    - JSON 兜底解析用 raw_decode，失败统一带 stage 上下文；
    - AIMessage.content 为多模态列表时提取文本，而非 str() 出 Python repr。
"""

from __future__ import annotations

import json
import random
import re
import threading
import time
from typing import Any

import httpx2
from langchain_core.messages import HumanMessage, SystemMessage

from .logger import logger
from .tracing import KIND_LLM, get_core, span
from .tracing.sanitize import io_payload, text_or_summary

_CODE_FENCE = re.compile(r"^```(?:json)?\s*|\s*```$", re.IGNORECASE)
_DECODER = json.JSONDecoder()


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
        return status == 429 or 500 <= status < 600
    name = type(exc).__name__.lower()
    transient_hints = ("timeout", "connection", "ratelimit", "rate_limit", "unavailable")
    if any(hint in name for hint in transient_hints):
        return True
    # OpenAI SDK 的 APIConnectionError/APITimeoutError 等通常带上述名字；
    # 其余未知异常保守地不重试，避免把认证/参数错误放大成多次请求。
    return False


def _messages_payload(
    system: str, user: str, capture: bool, max_text: int
) -> list[dict[str, Any]]:
    """按 LangSmith / OpenAI 兼容的消息格式组装 LLM 输入。

    content 必须是**字符串**：一旦变成 dict，UI 的对话渲染与 Playground 就失效，
    所以关闭捕获时用 ``text_or_summary`` 的占位摘要而不是结构化摘要。
    """
    payload: list[dict[str, Any]] = []
    if system:
        payload.append(
            {"role": "system", "content": text_or_summary(system, capture=capture, max_text=max_text)}
        )
    payload.append(
        {"role": "user", "content": text_or_summary(user, capture=capture, max_text=max_text)}
    )
    return payload


def _usage_attrs(response: Any) -> dict[str, Any]:
    """从 AIMessage 提取 token 用量与结束原因（不同 SDK 版本字段位置不同）。"""
    attrs: dict[str, Any] = {}
    usage = getattr(response, "usage_metadata", None) or {}
    if isinstance(usage, dict):
        for source, target in (
            ("input_tokens", "llm.tokens.input"),
            ("output_tokens", "llm.tokens.output"),
            ("total_tokens", "llm.tokens.total"),
        ):
            if usage.get(source) is not None:
                attrs[target] = usage[source]
    meta = getattr(response, "response_metadata", None) or {}
    if isinstance(meta, dict):
        finish = meta.get("finish_reason")
        if finish:
            attrs["llm.finish_reason"] = str(finish)
        model = meta.get("model_name")
        if model:
            attrs["llm.response.model"] = str(model)
    return attrs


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
        hint: str = "请在 .env 或环境变量中设置后重试",
    ) -> None:
        self.base_url = base_url
        self.api_key = api_key
        self.model = model
        self.retries = max(0, int(retries))
        self.max_tokens = max(1, int(max_tokens))
        self.http_client = (
            http_client
            if http_client is not None
            else make_http_client(read_timeout=read_timeout)
        )
        self.default_temperature = temperature
        self.hint = hint
        self._llms: dict[float, Any] = {}
        self._llm_lock = threading.Lock()

    def get_llm(self, temperature: float | None = None):
        """按 temperature 懒加载并缓存 ChatOpenAI（每个温度一个实例）。

        不在共享实例上改 temperature，避免并发节点互相污染配置。
        """
        temp = self.default_temperature if temperature is None else float(temperature)
        with self._llm_lock:
            llm = self._llms.get(temp)
            if llm is None:
                llm = self._make_llm(temp)
                self._llms[temp] = llm
            return llm

    def _make_llm(self, temperature: float):
        if not self.api_key:
            raise RuntimeError(f"LLM_API_KEY 未配置：{self.hint}")
        from langchain_openai import ChatOpenAI

        return ChatOpenAI(
            base_url=self.base_url,
            api_key=self.api_key,
            model=self.model,
            http_client=self.http_client,
            temperature=temperature,
            # 必须显式给：网关默认输出上限约 1k token，长输出（多平台版本）会被
            # 静默截断，下游 JSON 解析直接失败。
            max_tokens=self.max_tokens,
        )

    def invoke(self, system: str, user: str, temperature: float | None = None) -> str:
        """统一调用入口：system + user 双消息，瞬态失败自动重试（指数退避）。

        整个重试过程包在**一个** ``llm.invoke`` span 里：重试是同一逻辑调用的
        内部细节，摊成多个 span 只会让 trace 变噪；重试次数用属性 + event 记录。
        """
        if not user:
            raise ValueError("user 提示词为空，无法调用 LLM")
        messages = []
        if system:
            messages.append(SystemMessage(content=system))
        messages.append(HumanMessage(content=user))

        llm = self.get_llm(temperature)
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
                "llm.prompt.system": io_payload(system, capture=capture, max_text=max_text),
                "llm.prompt.user": io_payload(user, capture=capture, max_text=max_text),
            },
        ) as trace_span:
            # 输入/输出按 LangSmith 官方消息格式落（inputs.messages / outputs.messages），
            # 这样 UI 能按对话渲染、能直接送 Playground 复跑；token 用量等指标仍走属性，
            # 由适配器翻译成 usage_metadata（属性与 IO 分离见 contract.py 的说明）。
            trace_span.set_inputs({"messages": _messages_payload(system, user, capture, max_text)})
            last_exc: Exception | None = None
            for attempt in range(self.retries + 1):
                try:
                    response = llm.invoke(messages)
                    content = _extract_text(response.content)
                    if not content.strip():
                        raise ValueError("模型返回空内容")
                    trace_span.set_attribute("llm.attempts", attempt + 1)
                    trace_span.set_attributes(_usage_attrs(response))
                    trace_span.set_attribute(
                        "llm.response",
                        io_payload(content, capture=capture, max_text=max_text),
                    )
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
                except Exception as exc:
                    last_exc = exc
                    if attempt >= self.retries or not _is_transient(exc):
                        raise
                    delay = min(2 ** attempt, 8) + random.uniform(0, 0.3)
                    trace_span.add_event(
                        "retry", attempt=attempt + 1, error=type(exc).__name__
                    )
                    logger.info(
                        f"[llm] 瞬态错误，{delay:.1f}s 后重试 {attempt + 1}/{self.retries}：{exc}"
                    )
                    time.sleep(delay)
            raise last_exc  # type: ignore[misc]

    def invoke_json(
        self, system: str, user: str, *, stage: str = "", temperature: float | None = None
    ) -> dict[str, Any]:
        """调用 LLM 并解析为 JSON 对象；报错信息带阶段名，便于定位。"""
        return parse_json_object(
            self.invoke(system, user, temperature=temperature), stage=stage
        )
