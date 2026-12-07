"""GraphService：复用公共门面基类（薄适配层）。

只封装 LangGraph 技术层，不承担建任务/改任务状态等业务职责。
方法全部同步，调用方负责放进线程池。
"""

from __future__ import annotations

from common.service import BaseGraphService

from . import runtime as _runtime


class GraphService(BaseGraphService):
    """文章图工作流服务门面：路由层与 worker 线程池的统一接口。"""

    def __init__(self) -> None:
        super().__init__(_runtime)

    @property
    def model(self) -> str:
        """当前生成模型名（落库到 article.model 用）。"""
        from .config import LLM_MODEL

        return LLM_MODEL


_GRAPH_SERVICE: GraphService | None = None


def get_graph_service() -> GraphService:
    """取 GraphService 单例（懒初始化，进程内唯一）。"""
    global _GRAPH_SERVICE
    if _GRAPH_SERVICE is None:
        _GRAPH_SERVICE = GraphService()
    return _GRAPH_SERVICE
