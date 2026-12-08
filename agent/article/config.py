"""文章图 LLM 配置：公共 LLMInvoker 的图级实例。

配置来自图包内置的 GraphSettings（.env / 环境变量，密钥不入码），
不依赖 app.core.config。HTTP client 与重试/解析逻辑统一在 common.llm。
"""

from common.llm import LLMInvoker, make_http_client, parse_json_object
from common.settings import resolve_tls_verify
from .logger import logger
from .settings import get_graph_settings

# LLM 连接参数（环境变量：LLM_BASE_URL / LLM_API_KEY / LLM_MODEL / LLM_RETRIES）
_settings = get_graph_settings()
LLM_BASE_URL = _settings.LLM_BASE_URL
LLM_API_KEY = _settings.LLM_API_KEY
LLM_MODEL = _settings.LLM_MODEL
LLM_RETRIES = max(0, int(_settings.LLM_RETRIES))

if not LLM_API_KEY:
    logger.warning("[llm] ⚠️ 未设置 LLM_API_KEY（.env 或环境变量），调用将无法通过鉴权")

# TLS 默认强校验（公共层统一解析 CA）。变量名 unsafe_http_client 保留以兼容外部引用。
_verify: bool | str = resolve_tls_verify(_settings)
unsafe_http_client = make_http_client(
    verify=_verify, read_timeout=_settings.LLM_READ_TIMEOUT
)

_invoker = LLMInvoker(
    base_url=LLM_BASE_URL,
    api_key=LLM_API_KEY,
    model=LLM_MODEL,
    retries=LLM_RETRIES,
    http_client=unsafe_http_client,
    read_timeout=_settings.LLM_READ_TIMEOUT,
    max_tokens=_settings.LLM_MAX_TOKENS,
    retry_deadline=_settings.LLM_RETRY_DEADLINE,
    retry_base_delay=_settings.LLM_RETRY_BASE_DELAY,
    retry_max_delay=_settings.LLM_RETRY_MAX_DELAY,
    thinking_fallback=_settings.LLM_THINKING_FALLBACK,
    json_repair=_settings.LLM_JSON_REPAIR,
    hint="请在 agent 工程的 .env 或环境变量中设置后重试",
)


def invoke(system: str, user: str) -> str:
    """统一同步调用入口：system + user 双消息，失败自动重试。"""
    return _invoker.invoke(system, user)


def invoke_json(system: str, user: str, *, stage: str = "") -> dict:
    """调用并解析为 JSON 对象（兼容 ```json 包裹）。"""
    return _invoker.invoke_json(system, user, stage=stage)


__all__ = [
    "LLM_BASE_URL", "LLM_API_KEY", "LLM_MODEL", "LLM_RETRIES",
    "unsafe_http_client", "invoke", "invoke_json", "parse_json_object",
    "get_llm",
]

get_llm = _invoker.get_llm
