"""工作流图装配：复用公共 GraphBuilder（薄适配层）。

节点与边仍由本图包声明；装配/编译/双入口（server_graph 与 get_graph）
的统一逻辑在 common.builder。

⚠️ server_graph() 必须返回未编译图，由 Aegra 注入平台 checkpointer；
   get_graph() 是进程内编译单例，同一进程只 compile 一次。
"""

from langgraph.graph import StateGraph

from common.builder import GraphBuilder

from .edges import wire_edges
from .nodes import (
    auto_check,
    generate_draft,
    generate_multi_platform,
    generate_outline,
    human_final_review,
    human_review_outline,
    re_generate_outline,
)
from .saver import get_checkpointer
from .state import ArticleState

_builder = GraphBuilder(
    state_schema=ArticleState,
    nodes=(
        ("generate_outline", generate_outline),
        ("human_review_outline", human_review_outline),
        ("re_generate_outline", re_generate_outline),
        ("generate_draft", generate_draft),
        ("generate_multi_platform", generate_multi_platform),
        ("auto_check", auto_check),
        ("human_final_review", human_final_review),
    ),
    wire_edges=wire_edges,
    get_checkpointer=get_checkpointer,
)

assemble_graph = _builder.assemble_graph
build_graph = _builder.build_graph
server_graph = _builder.server_graph
get_graph = _builder.get_graph

__all__ = ["assemble_graph", "build_graph", "server_graph", "get_graph", "StateGraph"]
