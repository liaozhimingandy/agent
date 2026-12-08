"""音乐生成工作流状态契约：MusicState TypedDict + 审核决定常量。

字段与 prompts/ 模板变量一一对应；阶段产物以 dict 形式留在 state 中，
由 LangGraph checkpointer 负责断点持久化，不依赖原后端的 songs 表与
ArtifactStore 文件产物。
"""

from __future__ import annotations

from typing import Any, TypedDict

REVIEW_PASS = "pass"
REVIEW_REJECT = "reject"
REVIEW_MODIFY = "modify"


class MusicState(TypedDict):
    song_id: str                 # 作品标识（可选）；产物目录按 thread_id 生成，不用它
    user_input: str              # 用户原始创作需求
    title: str                    # 用户提交的初始标题
    instrumental: bool           # 是否纯音乐
    need_review: bool            # 是否在生成音频前暂停等待人工确认
    planning: dict[str, Any]     # 阶段1：creation_spec
    lyrics: dict[str, Any]       # 阶段2：分段歌词
    polished: dict[str, Any]     # 阶段3：润色歌词 + 旋律演唱设计
    music_plan: dict[str, Any]   # 阶段4：ACE-Step 制作方案
    review_decision: str         # 人工确认结果：pass / reject
    review_suggest: str          # 人工意见（保留字段，便于扩展）
    music_result: dict[str, Any] # 阶段5：音频路径 / 远端 task_id
