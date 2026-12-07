"""公共日志出口：复用 Aegra 自带的 structlog，不再引入第二套日志库。

原先用 loguru 独立输出，与 Aegra 的 structlog 形成两套日志栈（两套格式、
两份配置、时区补丁只覆盖一边）。改为 structlog 后：

- 各图包沿用 ``from .logger import logger``，调用形式不变（info/warning/error/debug/exception）；
- Aegra 启动时配置的 structlog 全局处理器对图包日志同样生效，格式/时区统一；
- 独立脚本调试时落到 structlog 默认 ConsoleRenderer（带本地时间戳）。

本模块不 configure：配置权交给 Aegra 或本地启动脚本，避免覆盖宿主设置。
"""

import structlog

logger = structlog.get_logger("agent")

__all__ = ["logger"]
