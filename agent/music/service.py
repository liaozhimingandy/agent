"""GraphService：复用公共门面基类（薄适配层）。

方法全部同步，调用方负责放进线程池；只封装 LangGraph 技术层，不承担
作品表/配额/限流等业务职责（那些仍属于原 FastAPI 后端）。
"""

from __future__ import annotations

from common.service import BaseGraphService

from . import runtime as _runtime


class GraphService(BaseGraphService):
    """音乐图工作流服务门面。"""

    def __init__(self) -> None:
        super().__init__(_runtime)

    @property
    def model(self) -> str:
        """当前 LLM 模型名。"""
        from .config import LLM_MODEL

        return LLM_MODEL

    @property
    def music_model(self) -> str:
        """当前音乐生成模型名。"""
        from .settings import get_graph_settings

        return get_graph_settings().MUSIC_MODEL

    def initial_state(self, material: dict, need_review: bool | None = None) -> dict:
        """不传 need_review 时沿用 material 显式值；都没有则默认 False（全自动）。"""
        return super().initial_state(material, need_review=need_review)


_GRAPH_SERVICE: GraphService | None = None


def get_graph_service() -> GraphService:
    """取 GraphService 进程级单例（懒初始化）。"""
    global _GRAPH_SERVICE
    if _GRAPH_SERVICE is None:
        _GRAPH_SERVICE = GraphService()
    return _GRAPH_SERVICE
