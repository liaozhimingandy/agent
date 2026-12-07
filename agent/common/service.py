"""公共 GraphService 门面基类：路由层与 worker 线程的统一执行接口。

只封装 LangGraph 技术层（执行/探测/resume/初始 state），不承担建任务、
改任务状态等业务职责。方法全部同步，调用方负责放进线程池。

各图包继承本类，注入自己的 runtime，并覆盖 model 与 need_review 默认值。
"""

from __future__ import annotations

from typing import Any


class BaseGraphService:
    """LangGraph 工作流服务门面（通用部分）。"""

    def __init__(self, runtime: Any) -> None:
        self._runtime = runtime

    @property
    def model(self) -> str:
        """当前生成模型名（由各图包覆盖，未覆盖是编程错误）。"""
        raise NotImplementedError("图包必须覆盖 model 属性")

    def run_step(self, step_input: dict | object | None, thread_id: str) -> dict:
        """驱动工作流执行一段，返回 paused|done|error 及 state。

        step_input 三种形态：初始 state dict / Command 恢复指令 / None 续跑。
        """
        return self._runtime.run_graph_step(step_input, thread_id)

    def resume_command(self, decision: str, suggest: str = "") -> object:
        """构造审批恢复指令（封装 langgraph Command，隔离依赖）。"""
        return self._runtime.resume_command(decision, suggest)

    def initial_state(self, material: dict, need_review: bool | None = None) -> dict:
        """由素材 dict 组装初始 state。

        need_review 不传时沿用 material 里的显式值；都没有则用各图默认值。
        这样避免 material 里显式传的 need_review 被参数默认值静默覆盖。
        """
        return self._runtime.initial_state_from_material(
            material, need_review=need_review
        )

    def run(self, material: dict, thread_id: str, auto_approve: bool = True) -> dict:
        """一键跑完整工作流；分段接口共用同一份图与执行逻辑。"""
        return self._runtime.run_one(material, thread_id, auto_approve=auto_approve)

    def has_checkpoint(self, thread_id: str) -> bool:
        """thread 是否已有 checkpoint（能否断点续跑）。"""
        return self._runtime.has_checkpoint(thread_id)

    def pending_interrupt(self, thread_id: str) -> dict | None:
        """checkpoint 是否停在未答复的 interrupt（返回其 value dict）。"""
        return self._runtime.pending_interrupt(thread_id)
