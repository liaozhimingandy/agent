"""Graph Runtime：复用公共 GraphRuntime（薄适配层 + 业务 state/打印）。

分段执行、断点探测、resume 与自动跑完循环在 common.runtime；这里只提供
文章图特有的初始 state 构造与最终产物打印。

同步实现：调用方（FastAPI 服务层 / worker 线程池）负责放进线程，
不阻塞事件循环。
"""

from __future__ import annotations

from .builder import get_graph
from .logger import logger
from .saver import _manager as checkpointer_manager
from .state import REVIEW_PASS, ArticleState
from common.runtime import GraphRuntime


def _build_initial_state(pick: dict) -> ArticleState:
    """正文素材来自 DAL get_event_material()，已关联 news 表取好并截断。"""
    return {
        "event_title": pick.get("event_title") or "",
        "event_summary": pick.get("event_summary") or "",
        "source_contents": pick.get("source_contents") or [],
        "source_urls": pick.get("source_urls") or [],
        "need_review": bool(pick.get("need_review", True)),
        "outline": "",
        "outline_review": "",
        "modify_suggest": "",
        "draft": "",
        "multi_platform": {},
        "check_report": "",
        "final_review": "",
        "final_article": "",
    }


def _print_final(state: dict) -> None:
    """打印最终产出：定稿 + 多平台版本（CLI/脚本调试用）。"""
    import json

    logger.info("\n===== 🎉 流水线执行完毕 =====")
    logger.info("【定稿文章 final_article】")
    logger.info(state.get("final_article", ""))
    logger.info("\n📱 多平台版本：")
    logger.info(json.dumps(state.get("multi_platform") or {}, ensure_ascii=False, indent=2))


def _describe_material(pick: dict, thread_id: str) -> str:
    return f"event={pick.get('id') or thread_id} thread={thread_id} {pick.get('event_title') or ''}"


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
    """need_review 不传时沿用 material 中的显式值（默认仍为 True）。"""
    return _runtime.initial_state_from_material(material, need_review=need_review)


def run_one(material: dict, thread_id: str, auto_approve: bool = True) -> dict:
    """一键跑完并自动通过断点；失败返回空 dict（保持原有约定）。"""
    return _runtime.run_one(
        material, thread_id, auto_approve=auto_approve, error_as_empty=True
    )
