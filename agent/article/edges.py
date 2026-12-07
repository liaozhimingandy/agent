"""工作流的边与路由：普通边、条件边、人工审核后的流转逻辑。

对应 LangGraph 官方 Graph API 的边组织思想：节点（nodes.py）只负责状态
更新，节点间的流转（含 HITL 审核后的走向）集中在本模块，builder.py 只做
装配。业务路由不在 Service 层重复实现——Service 只消费图执行结果。

本模块零 Web 依赖（与 workflow 核心解耦约束一致）。
"""

from __future__ import annotations

from langgraph.graph import END

from .state import ArticleState


def route_outline(state: ArticleState):
    """大纲审核后的条件路由（原 nodes.route_outline，逻辑零改动）。

    pass    -> 进入母稿生成；
    modify  -> 按修改意见重写大纲，重写后再次回到人工审核；
    reject / 其他 -> 直接结束（稿件不落库，任务按审核拒绝语义处理）。
    """
    if state["outline_review"] == "pass":
        return "generate_draft"
    if state["outline_review"] == "modify":
        return "re_generate_outline"
    return END


def wire_edges(builder) -> None:
    """向 StateGraph 注册全部普通边与条件边（原 builder 内联装配，零改动）。"""
    builder.set_entry_point("generate_outline")
    builder.add_edge("generate_outline", "human_review_outline")
    builder.add_conditional_edges("human_review_outline", route_outline, {
        "generate_draft": "generate_draft",
        # 修复：此前误映射到 generate_outline，人工修改意见从未被真正使用
        "re_generate_outline": "re_generate_outline",
        END: END,
    })
    # re_generate_outline 必须显式回到人工审核，否则节点执行后无出边、流程直接结束
    builder.add_edge("re_generate_outline", "human_review_outline")
    builder.add_edge("generate_draft", "generate_multi_platform")
    builder.add_edge("generate_multi_platform", "auto_check")
    builder.add_edge("auto_check", "human_final_review")
    # 终审 pass/reject 都结束；reject 的稿件会以 review 状态落库
    builder.add_edge("human_final_review", END)
