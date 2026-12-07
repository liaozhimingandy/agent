"""公共 Checkpointer 管理：Postgres -> SQLite -> Memory 三级降级。

优先级：
    1. PostgresSaver：配置了 DSN 时用 psycopg_pool 连接池（断线自动重连）；
    2. SqliteSaver：显式设置 AP_CHECKPOINT_SQLITE（PG 不可用时也会尝试）；
    3. MemorySaver：兜底，仅影响断点续跑，不影响正常生成。

健壮性要点：
    - 单例初始化用双重检查锁，避免并发重复建池/重复 DDL；
    - 建池后 setup() 失败会关闭已打开的池，不泄漏连接；
    - 暴露 backend 属性，让调用方知道当前是否真的有持久化；
    - close() 按 PostgresSaver 实际持有的 conn 属性判断后端（不是 pool）；
    - 进程退出时通过 atexit 兜底关闭。
"""

from __future__ import annotations

import atexit
import re
import sqlite3
import threading
from pathlib import Path
from typing import Any, Callable

from .logger import logger as _default_logger

_DSN_SECRET = re.compile(r"(?<=://)[^/@]+:[^/@]*@")


def _safe_exc(exc: BaseException) -> str:
    """异常文本脱敏：去掉 DSN 里的 user:password@，避免密码进日志。"""
    text = f"{type(exc).__name__}: {exc}"
    return _DSN_SECRET.sub("***:***@", text)


class CheckpointerManager:
    """惰性构建并缓存 checkpointer（进程内单例），负责生命周期关闭。"""

    def __init__(
        self,
        get_settings: Callable[[], Any],
        *,
        logger=None,
    ) -> None:
        self._get_settings = get_settings
        self._logger = logger or _default_logger
        self._cp = None
        self._backend = "none"
        self._lock = threading.Lock()
        atexit.register(self.close)

    @property
    def backend(self) -> str:
        """当前后端：postgres | sqlite | memory | none（尚未初始化）。"""
        return self._backend

    def get(self):
        if self._cp is not None:
            return self._cp
        with self._lock:
            if self._cp is not None:  # 双重检查
                return self._cp
            self._cp, self._backend = self._create()
            return self._cp

    def _create(self):
        settings = self._get_settings()
        dsn = settings.database_dsn
        if dsn:
            # pool 必须在 try 外声明：失败时才能确保 close。
            pool = None
            try:
                from langgraph.checkpoint.postgres import PostgresSaver
                from psycopg_pool import ConnectionPool

                # autocommit 是 PostgresSaver 硬要求；
                # prepare_threshold=None 适配 PgBouncer 事务池
                pool = ConnectionPool(
                    dsn,
                    min_size=1,
                    max_size=4,
                    open=True,
                    kwargs={"autocommit": True, "prepare_threshold": None},
                )
                cp = PostgresSaver(pool)
                cp.setup()  # 幂等：创建 checkpoint 表
                self._logger.info("[saver] 检查点已连接 Postgres 连接池")
                return cp, "postgres"
            except Exception as exc:
                self._logger.warning(
                    f"[saver] Postgres 检查点不可用，降级：{_safe_exc(exc)}"
                )
                if pool is not None:
                    try:
                        pool.close()
                    except Exception as close_exc:
                        self._logger.warning(
                            f"[saver] 关闭失败的连接池异常：{_safe_exc(close_exc)}"
                        )

        sqlite_path = settings.AP_CHECKPOINT_SQLITE.strip()
        if sqlite_path:
            try:
                from langgraph.checkpoint.sqlite import SqliteSaver

                cp = SqliteSaver(self._open_sqlite(sqlite_path))
                self._logger.info(f"[saver] 检查点使用 SQLite 文件：{sqlite_path}")
                return cp, "sqlite"
            except ImportError:
                self._logger.warning(
                    "[saver] 未安装 langgraph-checkpoint-sqlite，降级内存"
                )
            except Exception as exc:
                self._logger.warning(
                    f"[saver] SQLite 检查点不可用，降级内存：{_safe_exc(exc)}"
                )
        elif not dsn:
            self._logger.warning("[saver] 未配置数据库 DSN，检查点使用进程内内存")

        from langgraph.checkpoint.memory import MemorySaver

        return MemorySaver(), "memory"

    @staticmethod
    def _open_sqlite(path: str):
        """SqliteSaver 要求 check_same_thread=False。"""
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        return sqlite3.connect(path, check_same_thread=False)

    def close(self) -> None:
        """幂等关闭并复位单例（与 get 共用锁；atexit 兜底调用）。"""
        with self._lock:
            cp = self._cp
            self._cp = None
            backend = self._backend
            self._backend = "none"
        if cp is None:
            return
        # PostgresSaver 把连接池存在 self.conn；SqliteSaver 也是 conn，
        # 用后端标记区分，避免误报"SQLite 连接已关闭"。
        conn = getattr(cp, "conn", None)
        if conn is None:
            return
        try:
            conn.close()
            label = "Postgres 连接池" if backend == "postgres" else "SQLite 连接"
            self._logger.info(f"[saver] 检查点 {label} 已关闭")
        except Exception as exc:
            self._logger.warning(f"[saver] 关闭检查点连接异常：{_safe_exc(exc)}")
