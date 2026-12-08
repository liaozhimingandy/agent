"""公共 Graph Runtime：LangGraph 分段执行原语（不含业务任务职责）。

职责边界：
    - run_graph_step         分段执行（dict / Command / None 三种输入）
    - has_checkpoint         断点探测
    - pending_interrupt      HITL 暂停点探测
    - resume_command         构造审批恢复指令
    - initial_state_from_material  素材 -> 初始 state
    - run_one                一键跑完（auto-approve，脚本/批量场景）

各图包注入 get_graph、logger、初始 state 构造器、最终产物打印器；common
不感知 ArticleState / MusicState 或任何业务字段。同步实现：调用方负责放进
线程池，不阻塞事件循环。
"""

from __future__ import annotations

import threading
import weakref
from typing import Any, Callable

from langgraph.types import Command

from .tracing import trace_run

# resume 输入的实际类型；用 Any 兼容跨版本 Command 实现
StepInput = dict | Any | None


class GraphRuntime:
    """可复用的图执行器；业务差异通过构造参数注入。"""

    def __init__(
        self,
        *,
        get_graph: Callable[[], Any],
        logger,
        review_pass: str = "pass",
        build_initial_state: Callable[[dict], dict] | None = None,
        print_final: Callable[[dict], None] | None = None,
        describe_material: Callable[[dict, str], str] | None = None,
        get_checkpointer: Callable[[], Any] | None = None,
    ) -> None:
        self._get_graph = get_graph
        self._logger = logger
        self._review_pass = review_pass
        self._build_initial_state = build_initial_state or (lambda pick: dict(pick))
        self._print_final = print_final
        self._describe_material = describe_material or (
            lambda _pick, thread_id: thread_id
        )
        self._get_checkpointer = get_checkpointer
        # 同一 thread_id 的 stream 必须串行：并发会交错写同一条 checkpoint 链。
        # 用弱引用字典避免锁随 thread_id 无限累积（调用期间由栈帧持有强引用）。
        self._thread_locks: weakref.WeakValueDictionary[str, threading.Lock] = (
            weakref.WeakValueDictionary()
        )
        self._thread_guard = threading.Lock()

    def _thread_lock(self, thread_id: str) -> threading.Lock:
        """取该 thread 的独占锁（不存在则创建）。"""
        with self._thread_guard:
            lock = self._thread_locks.get(thread_id)
            if lock is None:
                lock = threading.Lock()
                self._thread_locks[thread_id] = lock
            return lock

    def run_graph_step(self, step_input: dict | object | None, thread_id: str) -> dict:
        """分段执行入口：同一 thread_id 串行化，避免并发污染 checkpoint。"""
        with self._thread_lock(thread_id):
            # 显式 trace 边界：脚本/worker 路径能精确知道一段执行何时结束。
            # Aegra 直接调图不走这里，那条路径由节点包装器 + 空闲收尾负责。
            with trace_run("graph.step", thread_id=thread_id) as run_span:
                if run_span is not None:
                    # 显式边界顺带声明"这段执行吃了什么"：Command/None 续跑场景
                    # 输入不是完整 state，所以只记原始入参，由脱敏层处理形状。
                    run_span.set_inputs({"input": step_input})
                result = self._run_step(step_input, thread_id)
                if run_span is not None:
                    run_span.set_outputs(result)
                    run_span.set_attributes(
                        {
                            "run.status": result.get("status", ""),
                            "run.last_node": result.get("last_node", ""),
                        }
                    )
                    if result.get("status") == "error":
                        run_span.record_exception(
                            result.get("error_msg") or "workflow failed"
                        )
                return result

    def _run_step(self, step_input: dict | object | None, thread_id: str) -> dict:
        """驱动工作流执行「一段」：直到 HITL 断点或跑完。

        返回：
            {"status": "paused", "state", "interrupt", "stage", "last_node"}
            {"status": "done",   "state", "interrupt": None, "stage": "", ...}
            {"status": "error",  "state": {}, "error_msg": ..., "last_node": ...}

        thread_id 必须每次运行唯一，否则旧 checkpoint 会污染输入。
        """
        config = {"configurable": {"thread_id": thread_id}}
        last_node = ""
        if step_input is None and self._get_checkpointer is not None:
            backend = getattr(self._get_checkpointer(), "backend", "unknown")
            if backend == "memory":
                self._logger.warning(
                    "[runtime] 当前检查点为内存后端（进程重启后断点丢失），"
                    "从 checkpoint 续跑可能无法恢复，建议配置 DATABASE_URL 或 AP_CHECKPOINT_SQLITE"
                )
        try:
            # dict=初始 state / None=从 checkpoint 续跑 / Command=恢复审核
            for chunk in self._get_graph().stream(
                step_input, config=config, stream_mode="updates"
            ):
                for node_name, update in chunk.items():
                    if node_name == "__interrupt__":
                        interrupts = list(update)
                        if not interrupts:
                            continue
                        it = interrupts[0]
                        value = it.value if hasattr(it, "value") else it
                        stage = (
                            value.get("stage", "") if isinstance(value, dict) else ""
                        )
                        self._logger.info(
                            f"[runtime] 工作流暂停等待审核：stage={stage} thread={thread_id}"
                        )
                        return {
                            "status": "paused",
                            "state": dict(self._graph_state(config)),
                            "interrupt": value,
                            "stage": stage,
                            "last_node": last_node,
                        }
                    last_node = node_name
                    self._logger.info(
                        f"👉 执行节点：【{node_name}】，输出字段：{list(update.keys())}"
                    )
        except Exception as exc:
            # 记录完整 traceback 便于定位，但错误结果只带简短消息（调用方可能落库）
            self._logger.exception(f"[runtime] 工作流执行失败：{type(exc).__name__}: {exc}")
            partial = dict(self._graph_state(config))
            return {
                "status": "error",
                "state": partial,
                "interrupt": None,
                "error_msg": f"{type(exc).__name__}: {exc}",
                "last_node": last_node,
            }

        state = dict(self._graph_state(config))
        if not state:
            # 只有初始 dict 才可用于构造初始 state；Command/None 走这里说明
            # checkpoint 已丢失，显式报错而不是把 Command 当 dict 造成 AttributeError。
            if isinstance(step_input, dict):
                state = self._build_initial_state(step_input)
            else:
                msg = "checkpoint 已丢失，无法从 Command/None 恢复，请用初始 state 重新开始"
                self._logger.error(f"[runtime] {msg}（thread={thread_id}）")
                return {
                    "status": "error",
                    "state": {},
                    "interrupt": None,
                    "error_msg": msg,
                    "last_node": last_node,
                }
        return {
            "status": "done",
            "state": state,
            "interrupt": None,
            "stage": "",
            "last_node": last_node,
        }

    def has_checkpoint(self, thread_id: str) -> bool:
        """thread 是否已有 checkpoint（能否断点续跑）。探测失败与不存在均返回 False。"""
        try:
            return bool(
                self._get_graph()
                .get_state({"configurable": {"thread_id": thread_id}})
                .values
            )
        except Exception as exc:
            self._logger.warning(f"[runtime] checkpoint 探测失败（thread={thread_id}）：{exc}")
            return False

    def pending_interrupt(self, thread_id: str) -> dict | None:
        """checkpoint 是否停在未答复的 interrupt，返回其 value dict。"""
        try:
            state = self._get_graph().get_state(
                {"configurable": {"thread_id": thread_id}}
            )
            for task in getattr(state, "tasks", ()) or ():
                for it in getattr(task, "interrupts", ()) or ():
                    value = it.value if hasattr(it, "value") else it
                    if isinstance(value, dict):
                        return value
        except Exception:
            pass
        return None

    def _graph_state(self, config: dict) -> dict:
        try:
            return self._get_graph().get_state(config).values or {}
        except Exception:
            return {}

    def resume_command(self, decision: str, suggest: str = "") -> object:
        """构造 resume 输入（封装 langgraph Command，隔离依赖）。"""
        return Command(resume={"decision": decision, "suggest": suggest})

    def initial_state_from_material(
        self, material: dict, need_review: bool | None = None
    ) -> dict:
        """由素材组装初始 state；need_review 显式传入时覆盖图包默认值。"""
        state = self._build_initial_state(material)
        if need_review is not None:
            state["need_review"] = bool(need_review)
        return state

    def run_one(
        self,
        material: dict,
        thread_id: str,
        auto_approve: bool = True,
        *,
        error_as_empty: bool = False,
    ) -> dict:
        """一键跑完工作流（默认自动通过审核断点），返回最终 state。

        auto_approve=False 且遇到断点时返回 paused 结果，交由调用方恢复。
        error_as_empty 兼容图包原有失败返回约定（article 返回 {}）。
        """
        pick = dict(material)
        self._logger.info(
            f"===== 开始执行：{self._describe_material(pick, thread_id)} ====="
        )
        step_input = self._build_initial_state(pick)
        seen = 0
        while True:
            result = self.run_graph_step(step_input, thread_id)
            status = result["status"]
            if status == "done":
                if self._print_final:
                    self._print_final(result["state"])
                return result["state"]
            if status == "error":
                self._logger.error(f"工作流执行失败：{result.get('error_msg')}")
                return {} if error_as_empty else result
            if not auto_approve:
                return result
            seen += 1
            if seen > 10:  # 防止异常循环导致死循环
                msg = "审核循环超过 10 次，中止"
                self._logger.error(msg)
                error = {
                    "status": "error",
                    "state": {},
                    "interrupt": None,
                    "error_msg": msg,
                }
                return {} if error_as_empty else error
            step_input = self.resume_command(self._review_pass)
