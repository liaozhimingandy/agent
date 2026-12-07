"""文章生成工作流包（业务代码 + 公共层薄适配）。

节点、状态、边、提示词在本目录；日志/配置/LLM/检查点/装配/运行时/门面等
公共基础设施在 ../common，两个图包共用同一份实现。本包可直接随 agent/
整目录复制进 Aegra / LangGraph Server 运行时，不需要业务 API 层。

    settings.py  图运行配置（继承 common.settings，声明 .env 策略）
    logger.py    日志出口（re-export common.logger）
    prompts.py   提示词加载器 + prompts/ 提示词正文
    config.py    LLM 调用实例（基于 common.llm.LLMInvoker）
    state.py     ArticleState TypedDict + 审核决定常量
    nodes.py     7 个节点函数（只做状态更新）
    saver.py     Checkpointer（re-export common.saver）
    builder.py   StateGraph 装配（基于 common.builder.GraphBuilder）
    edges.py     普通边/条件边/审核路由（wire_edges）
    runtime.py   Graph Runtime（基于 common.runtime.GraphRuntime）
    service.py   GraphService 门面（继承 common.service.BaseGraphService）

⚠️ 解耦约束：本包与 music 包互不 import；公共逻辑下沉到 common，不在本包
重复实现。对外 API（__init__ 导出）保持不变。
"""
from .builder import get_graph  # noqa: F401
from .edges import route_outline, wire_edges  # noqa: F401
from .service import GraphService, get_graph_service  # noqa: F401
from .config import LLM_BASE_URL, LLM_API_KEY, LLM_MODEL, LLM_RETRIES  # noqa: F401
from .runtime import (  # noqa: F401
    has_checkpoint,
    initial_state_from_material,
    pending_interrupt,
    resume_command,
    run_graph_step,
    run_one,
)
from .state import ArticleState, REVIEW_MODIFY, REVIEW_PASS, REVIEW_REJECT  # noqa: F401
