"""本地开发启动 Aegra，并把日志时间戳改为北京时间。

为什么需要这个脚本：
    Aegra 的日志配置在 aegra_api.utils.setup_logging 里硬编码了
    structlog.processors.TimeStamper(fmt="iso")，默认 utc=True，输出
    类似 2026-12-07T13:37:46Z。它没有时区配置项，设置 TZ 环境变量也无效。
    本脚本在 aegra_api.main 被导入（触发 setup_logging）之前替换该处理器，
    使 timestamp 输出 ISO 8601 的 +08:00 时间。

用法：
    uv run python serve_local.py
    PORT=2126 uv run python serve_local.py   # 端口被占用时换一个

容器内请继续使用原来的 `aegra serve`，不要走这个脚本。
"""

from __future__ import annotations

import datetime
import importlib.util
import os
import socket
import sys
from pathlib import Path
from zoneinfo import ZoneInfo

# 在导入任何 Aegra 模块之前替换时间戳处理器：aegra_cli / aegra_api.main
# 导入时就会初始化各自的日志，晚一步替换会漏掉启动初期的几行日志。
import structlog
import structlog.processors

_BEIJING = ZoneInfo("Asia/Shanghai")
_OriginalTimeStamper = structlog.processors.TimeStamper


class _BeijingTimeStamper(_OriginalTimeStamper):
    def __call__(self, logger, name, event_dict):  # noqa: ANN001, ANN003, ANN204
        event_dict[self.key] = datetime.datetime.now(tz=_BEIJING).isoformat()
        return event_dict


structlog.processors.TimeStamper = _BeijingTimeStamper

# aegra_api.main 在 import 阶段会先创建 executor/broker 并打两行日志，
# 之后才调用 setup_logging()。那两行走 structlog 默认配置，里面的
# TimeStamper 实例在 patch 之前就已经创建，所以这里顺手重置一次默认配置。
# setup_logging() 随后会重新 configure，不影响正式日志管线。
structlog.configure(
    processors=[
        structlog.stdlib.add_log_level,
        _BeijingTimeStamper(fmt="iso"),
        structlog.dev.ConsoleRenderer(colors=False, pad_level=True),
    ]
)

ROOT = Path(__file__).resolve().parent
os.environ.setdefault("AEGRA_CONFIG", str(ROOT / "aegra.json"))

# 与 aegra serve 一致：加载配置文件同目录的 .env。
from aegra_cli.env import load_env_file  # noqa: E402

# 始终按配置所在目录加载 .env（与 aegra serve 一致），不在则交给环境变量。
load_env_file(ROOT / ".env")


def _resolve_port() -> int:
    """解析 PORT，给出友好错误而不是裸 ValueError traceback。"""
    raw = os.environ.get("PORT", "2026")
    try:
        port = int(raw)
    except ValueError as exc:
        raise SystemExit(f"PORT 必须是整数，当前为 {raw!r}") from exc
    if not 1 <= port <= 65535:
        raise SystemExit(f"PORT 超出范围（1-65535）：{port}")
    return port


def _port_in_use(host: str, port: int) -> bool:
    """探测端口是否已被占用，便于给出针对性提示。"""
    probe_host = "127.0.0.1" if host in ("0.0.0.0", "") else host
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.settimeout(0.3)
        return sock.connect_ex((probe_host, port)) == 0


if __name__ == "__main__":
    import uvicorn

    host = os.environ.get("HOST", "0.0.0.0")
    port = _resolve_port()

    if _port_in_use(host, port):
        raise SystemExit(
            f"端口 {port} 已被占用。请停掉占用进程，或换端口启动：\n"
            f"    PORT=2126 uv run python serve_local.py"
        )

    # Windows 上 aegra serve 会强制这个 loop factory（psycopg 兼容）；
    # 用 find_spec 探测模块存在再启用，避免 Aegra 升级改名后 ImportError。
    loop: str = "auto"
    if sys.platform == "win32" and importlib.util.find_spec("aegra_api.utils.event_loop"):
        loop = "aegra_api.utils.event_loop:selector_loop_factory"

    uvicorn.run("aegra_api.main:app", host=host, port=port, loop=loop)
