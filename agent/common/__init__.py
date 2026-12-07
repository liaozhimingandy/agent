"""agent 工程公共基础层：两个图包共用的基础设施与运行时原语。

    logger.py    日志出口（复用 Aegra 的 structlog）
    settings.py  配置基类（LLM_* / AP_* 字段、DSN 组装、.env 查找）
    llm.py       LLM 同步调用（懒加载、重试、JSON 解析）
    saver.py     Checkpointer 三级降级与生命周期（Postgres/SQLite/Memory）
    builder.py   StateGraph 装配、编译单例与双入口
    runtime.py   分段执行、断点探测、resume、一键跑完
    service.py   GraphService 门面基类

依赖方向：common 不 import article / music；图特有配置、状态与节点由各图包
注入。这样两个图包保留薄适配层（对外 API 不变），重复逻辑只在本包维护一份。
"""

from .builder import GraphBuilder  # noqa: F401
from .llm import LLMInvoker, make_http_client, parse_json_object  # noqa: F401
from .logger import logger  # noqa: F401
from .runtime import GraphRuntime  # noqa: F401
from .saver import CheckpointerManager  # noqa: F401
from .service import BaseGraphService  # noqa: F401
from .settings import BaseGraphSettings, build_database_dsn, find_env_file  # noqa: F401
