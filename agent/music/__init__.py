"""音乐生成工作流包（自包含：仅依赖第三方库，不依赖原 FastAPI 后端）。

图需要的一切都在本目录内：配置、日志、提示词、LLM/音乐客户端、状态、节点、
边、装配、Checkpointer 与执行门面。可直接整目录复制进 Aegra / LangGraph
Server 运行时，不需要 app / dal / routers。

    settings.py   图运行配置（LLM / 音乐接口 / Checkpointer 环境变量）
    logger.py     日志出口（复用 Aegra 的 structlog）
    prompts.py    原后端 Jinja2 提示词模板 + 加载器
    config.py     LLM 连接参数与同步调用入口
    provider.py   ACE-Step 客户端 + 离线 Mock
    state.py      MusicState TypedDict + 审核决定常量
    nodes.py      6 个节点函数（只做状态更新）
    edges.py      普通边/条件边/审核路由
    saver.py      Checkpointer：Postgres / SQLite / 内存
    builder.py    StateGraph 装配 + 编译单例
    runtime.py    Graph Runtime：分段执行/探测/resume/run_one
    service.py    GraphService 门面

⚠️ 解耦约束：本包不得 import ace-step-studio/backend/app 下的任何模块。
"""

from .builder import get_graph  # noqa: F401
from .edges import route_review, wire_edges  # noqa: F401
from .service import GraphService, get_graph_service  # noqa: F401
from .config import LLM_API_KEY, LLM_BASE_URL, LLM_MODEL, LLM_RETRIES  # noqa: F401
from .runtime import (  # noqa: F401
    has_checkpoint,
    initial_state_from_material,
    pending_interrupt,
    resume_command,
    run_graph_step,
    run_one,
)
from .state import (  # noqa: F401
    MusicState,
    REVIEW_MODIFY,
    REVIEW_PASS,
    REVIEW_REJECT,
)
