"""工作流图装配：复用公共 GraphBuilder（薄适配层）。

节点与边由本图包声明；装配/编译/双入口（server_graph 与 get_graph）
的统一逻辑在 common.builder。

⚠️ server_graph() 返回未编译图，由 Aegra 注入平台 checkpointer；
   get_graph() 是进程内编译单例，同一进程只 compile 一次。
"""

from __future__ import annotations

from langgraph.graph import StateGraph

from common.builder import GraphBuilder

from .edges import wire_edges
from .nodes import (
    human_review,
    lyrics,
    music_generation,
    music_prompt,
    planning,
    polish,
)
from .saver import get_checkpointer
from .state import MusicState

_builder = GraphBuilder(
    state_schema=MusicState,
    nodes=(
        ("planning", planning),
        ("lyrics", lyrics),
        ("polish", polish),
        ("human_review", human_review),
        ("music_prompt", music_prompt),
        ("music_generation", music_generation),
    ),
    wire_edges=wire_edges,
    get_checkpointer=get_checkpointer,
)

assemble_graph = _builder.assemble_graph
build_graph = _builder.build_graph
server_graph = _builder.server_graph
get_graph = _builder.get_graph

__all__ = ["assemble_graph", "build_graph", "server_graph", "get_graph", "StateGraph"]
