"""公共图装配：StateGraph 节点/边装配 + 编译单例。

各图包只声明 state schema、节点列表与 wire_edges，装配/编译/双入口
（server_graph 与 get_graph）的统一逻辑在这里实现。

⚠️ 同一进程只 compile 一次；同一 thread_id 不可并发 stream（会交错写
同一条 checkpoint 链）。
"""

from __future__ import annotations

import threading
from typing import Any, Callable, Iterable

from langgraph.graph import StateGraph

from .tracing import instrument_node


class GraphBuilder:
    """装配并编译 StateGraph；节点/边由各图包注入。"""

    def __init__(
        self,
        *,
        state_schema: Any,
        nodes: Iterable[tuple[str, Callable]],
        wire_edges: Callable[[StateGraph], None],
        get_checkpointer: Callable[[], Any],
    ) -> None:
        self._state_schema = state_schema
        self._nodes = tuple(nodes)
        self._wire_edges = wire_edges
        self._get_checkpointer = get_checkpointer
        self._graph = None
        self._lock = threading.Lock()

    def assemble_graph(self) -> StateGraph:
        """只装配节点与边，返回未编译的 StateGraph。

        Aegra / LangGraph Server 会注入平台 checkpointer，因此 server_graph()
        必须返回未编译图，不能触发本地 DSN 连接。
        """
        builder = StateGraph(self._state_schema)
        for name, fn in self._nodes:
            # 统一的追踪注入点：节点无需感知 trace，包装器从 config 取
            # thread_id / user / 优先级，并在异常/中断时定终态。
            # 未启用追踪时 instrument_node 原样返回，零开销。
            builder.add_node(name, instrument_node(name, fn))
        self._wire_edges(builder)
        return builder

    def build_graph(self, checkpointer=None):
        """装配并编译（可显式注入 checkpointer，便于测试隔离）。"""
        return self.assemble_graph().compile(
            checkpointer=(
                checkpointer
                if checkpointer is not None
                else self._get_checkpointer()
            )
        )

    def server_graph(self) -> StateGraph:
        """Aegra graphs 入口：未编译图，由平台注入 checkpointer。"""
        return self.assemble_graph()

    def get_graph(self):
        """编译后的进程内单例（首次调用时编译并缓存，并发安全）。"""
        if self._graph is None:
            with self._lock:
                if self._graph is None:
                    self._graph = self.build_graph()
        return self._graph
