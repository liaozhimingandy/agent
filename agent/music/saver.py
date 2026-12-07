"""Checkpointer：复用公共 CheckpointerManager（薄适配层）。

Aegra Server 会注入自己的 checkpointer，server_graph() 不会调用本模块。
后端优先级与生命周期关闭逻辑统一在 common.saver。
"""

from common.saver import CheckpointerManager

from .logger import logger
from .settings import get_graph_settings

_manager = CheckpointerManager(get_graph_settings, logger=logger)

get_checkpointer = _manager.get
close_checkpointer = _manager.close

__all__ = ["get_checkpointer", "close_checkpointer"]
