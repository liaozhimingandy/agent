"""Graph Runtime：复用公共 GraphRuntime（薄适配层 + 业务 state/打印）。

分段执行、断点探测、resume 与自动跑完循环在 common.runtime；这里只提供
音乐图特有的初始 state 构造与最终产物打印。

同步实现：调用方（FastAPI 线程 / worker / CLI）负责放进线程池。
"""

from __future__ import annotations

import json

from common.runtime import GraphRuntime

from .builder import get_graph
from .logger import logger
from .saver import _manager as checkpointer_manager
from .state import REVIEW_PASS, MusicState


def _build_initial_state(pick: dict) -> MusicState:
    """由调用方传入的素材组装完整初始 state。"""
    return {
        "song_id": pick.get("song_id") or "",
        "user_input": pick.get("user_input") or pick.get("prompt") or "",
        "title": pick.get("title") or "",
        "instrumental": bool(pick.get("instrumental", False)),
        "need_review": bool(pick.get("need_review", False)),
        "planning": {},
        "lyrics": {},
        "polished": {},
        "music_plan": {},
        "review_decision": "",
        "review_suggest": "",
        "music_result": {},
    }


def _print_final(state: dict) -> None:
    """打印最终产出（CLI/脚本调试用）。"""
    result = state.get("music_result") or {}
    logger.info("===== 音乐生成完毕 =====")
    logger.info("标题：" + str(result.get("title") or ""))
    logger.info("音频：" + str(result.get("audio_path") or ""))
    logger.info(json.dumps(result, ensure_ascii=False, indent=2))


def _describe_material(pick: dict, thread_id: str) -> str:
    return (
        f"音乐生成：song={pick.get('song_id') or thread_id} "
        f"title={pick.get('title') or '无名之歌'}"
    )


_runtime = GraphRuntime(
    get_graph=get_graph,
    logger=logger,
    review_pass=REVIEW_PASS,
    build_initial_state=_build_initial_state,
    print_final=_print_final,
    describe_material=_describe_material,
    get_checkpointer=checkpointer_manager.get,
)


def run_graph_step(step_input: dict | object | None, thread_id: str) -> dict:
    return _runtime.run_graph_step(step_input, thread_id)


def has_checkpoint(thread_id: str) -> bool:
    return _runtime.has_checkpoint(thread_id)


def pending_interrupt(thread_id: str) -> dict | None:
    return _runtime.pending_interrupt(thread_id)


def resume_command(decision: str, suggest: str = "") -> object:
    return _runtime.resume_command(decision, suggest)


def initial_state_from_material(material: dict, need_review: bool | None = None) -> dict:
    """不传 need_review 时沿用 material 的显式值；都没有则默认 False（全自动）。"""
    return _runtime.initial_state_from_material(material, need_review=need_review)


def run_one(material: dict, thread_id: str, auto_approve: bool = True) -> dict:
    """一键跑完整工作流；默认自动通过人工审核断点。"""
    pick = dict(material)
    pick.setdefault("song_id", thread_id)
    return _runtime.run_one(pick, thread_id, auto_approve=auto_approve)
