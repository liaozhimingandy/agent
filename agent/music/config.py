"""LLM 连接配置与同步调用入口：复用公共 LLMInvoker。

图节点按 article 架构保持同步（LangGraph 同步 API）。CA 证书策略与离线
Mock 是音乐图特有逻辑，保留在本模块；重试、双消息、JSON 解析统一在
common.llm。
"""

from __future__ import annotations

from typing import Any

from common.llm import LLMInvoker, make_http_client
from common.settings import resolve_tls_verify
from .logger import logger
from .settings import ROOT_DIR, get_graph_settings

_settings = get_graph_settings()
LLM_BASE_URL = _settings.LLM_BASE_URL
LLM_API_KEY = _settings.LLM_API_KEY
LLM_MODEL = _settings.LLM_MODEL
LLM_RETRIES = max(0, int(_settings.LLM_RETRIES))
LLM_CA_CERT = _settings.LLM_CA_CERT
MOCK_MODE = bool(_settings.MUSIC_STUDIO_MOCK)
MUSIC_MODEL = _settings.MUSIC_MODEL


# TLS 默认强校验（公共层统一解析 CA）；CA 证书也可能放在同级 music/ 目录下。
_verify: bool | str = resolve_tls_verify(
    _settings,
    extra_dirs=(ROOT_DIR.parent / "music",),
)
_http_client = make_http_client(
    verify=_verify, read_timeout=_settings.LLM_READ_TIMEOUT
)

_invoker = LLMInvoker(
    base_url=LLM_BASE_URL,
    api_key=LLM_API_KEY,
    model=LLM_MODEL,
    retries=LLM_RETRIES,
    http_client=_http_client,
    read_timeout=_settings.LLM_READ_TIMEOUT,
    max_tokens=_settings.LLM_MAX_TOKENS,
    retry_deadline=_settings.LLM_RETRY_DEADLINE,
    retry_base_delay=_settings.LLM_RETRY_BASE_DELAY,
    retry_max_delay=_settings.LLM_RETRY_MAX_DELAY,
    thinking_fallback=_settings.LLM_THINKING_FALLBACK,
    json_repair=_settings.LLM_JSON_REPAIR,
    hint="请在 agent 工程的 .env 中设置",
)

get_llm = _invoker.get_llm


def invoke(system: str, user: str, temperature: float = 0.7) -> str:
    """统一同步调用入口，按 LLM_RETRIES 重试网络/响应异常。

    temperature 参数保留以兼容阶段调用约定；单例 LLM 统一用 0.7，
    避免在并发节点里修改共享实例的配置。
    """
    return _invoker.invoke(system, user)


def _mock_stage_result(stage: str, user: str, hints: dict[str, Any]) -> dict[str, Any]:
    """离线演示：按阶段返回满足节点校验的最小合法结构。"""
    seed = str(hints.get("original_request") or user).strip()[:120] or "一段温柔的回忆"
    title = str(hints.get("title") or "无名之歌")
    lyrics = {
        "intro": "风轻轻吹过窗台",
        "verse_1": f"{seed}\n把没说完的话收进口袋",
        "chorus_1": "就让这首歌 替我留下来\n在每一次回头时 都还在",
        "final_chorus": "就让这首歌 替我留下来",
    }
    song = {
        "title": title,
        "creative_concept": seed,
        "lyrics": lyrics,
        "vocal_melody_design": {"overall_direction": "自然、有旋律感的中文演唱"},
    }
    if stage == "planning":
        return {
            "schema_version": "1.0",
            "stage": "PLANNING",
            "status": "ready",
            "input_summary": {"original_request": seed, "interpreted_intent": seed},
            "creation_spec": {
                "basic": {"title": {"value": title}},
                "music": {"genre": ["华语流行"], "mood": ["温柔"], "tempo": {"bpm": 88}},
                "lyrics_direction": {"core_message": seed},
                "ai_music_prompt": {"positive_prompt": seed},
            },
        }
    if stage == "lyrics":
        return {"schema_version": "1.0", "stage": "LYRICS", "status": "completed", "song": song}
    if stage == "polish":
        polished = {**song, "lyrics": {**lyrics, "verse_1": f"{seed}\n把没说完的话 轻轻收进口袋"}}
        return {"schema_version": "1.1", "stage": "LYRICS", "status": "completed", "song": polished}
    if stage == "music_prompt":
        return {
            "schema_version": "1.3",
            "stage": "MUSIC_PROMPT",
            "status": "completed",
            "target_model": str(hints.get("target_model") or MUSIC_MODEL),
            "song": {"title": title, "lyrics": "[Verse 1]\n" + "\n".join(lyrics.values())},
            "music_prompts": {"style": "Mandarin pop ballad, warm vocal, soft piano, 88 BPM"},
            "ace_music_settings": {"duration_seconds": 30},
        }
    raise ValueError(f"未知的 Mock 阶段：{stage}")


def invoke_json(
    system: str, user: str, *, stage: str, temperature: float = 0.7, **hints: Any
) -> dict[str, Any]:
    """调用 LLM 并解析为 JSON 对象；报错信息带阶段名，便于定位。

    MUSIC_STUDIO_MOCK=true 时返回确定性的阶段结构，不发起网络请求。
    """
    if MOCK_MODE:
        return _mock_stage_result(stage, user, hints)
    if hints:
        logger.debug(f"[llm] 阶段 {stage} 的 hints 在真实调用中不参与请求：{sorted(hints)}")
    return _invoker.invoke_json(system, user, stage=stage, temperature=temperature)


__all__ = [
    "LLM_BASE_URL", "LLM_API_KEY", "LLM_MODEL", "LLM_RETRIES", "LLM_CA_CERT",
    "MOCK_MODE", "MUSIC_MODEL", "get_llm", "invoke", "invoke_json",
]
