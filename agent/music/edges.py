"""工作流的边与路由：节点只更新状态，流转逻辑集中在本模块。

五阶段全自动顺序执行；need_review=True 时在 human_review 暂停，
pass 才进入音频生成，reject 直接结束（避免产生不必要的生成费用）。
"""

from __future__ import annotations

from langgraph.graph import END

from .state import REVIEW_PASS, MusicState


def route_review(state: MusicState):
    """人工确认后的条件路由：通过 -> 生成音乐；拒绝 -> 结束。"""
    if state.get("review_decision") == REVIEW_PASS:
        return "music_prompt"
    return END


def wire_edges(builder) -> None:
    """向 StateGraph 注册全部普通边与条件边。"""
    builder.set_entry_point("planning")
    builder.add_edge("planning", "lyrics")
    builder.add_edge("lyrics", "polish")
    builder.add_edge("polish", "human_review")
    builder.add_conditional_edges(
        "human_review",
        route_review,
        {"music_prompt": "music_prompt", END: END},
    )
    builder.add_edge("music_prompt", "music_generation")
    builder.add_edge("music_generation", END)
