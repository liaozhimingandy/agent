"""Checkpointer：复用公共 CheckpointerManager（薄适配层）。

后端优先级 Postgres -> SQLite -> Memory 与生命周期关闭逻辑统一在
common.saver；这里只把本图的配置单例与 logger 注入进去。
"""

from common.saver import CheckpointerManager

from .logger import logger
from .settings import get_graph_settings

_manager = CheckpointerManager(get_graph_settings, logger=logger)

get_checkpointer = _manager.get
close_checkpointer = _manager.close

__all__ = ["get_checkpointer", "close_checkpointer"]
