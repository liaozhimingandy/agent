"""音乐生成工作流节点：五阶段创作 + 可选人工确认断点。

节点只做状态更新（输入 MusicState -> 输出增量），不读 HTTP Request，不写
业务数据库；阶段产物由 LangGraph checkpointer 持久化。节点与边的注册见
builder.py / edges.py。

    planning          阶段1：解析需求与歌曲策划
    lyrics            阶段2：原创歌词
    polish            阶段3：歌词润色 + 旋律演唱设计
    human_review      可选 HITL：生成音频前确认歌词（need_review=True 才暂停）
    music_prompt      阶段4：ACE-Step 制作方案
    music_generation  阶段5：调用音乐接口并下载音频

提示词沿用原后端 prompts/ 模板，经 Jinja2 渲染；LLM 调用统一走 config.invoke_json。
"""

from __future__ import annotations

import json
import uuid
from pathlib import Path
from typing import Any, Optional

from langchain_core.runnables import RunnableConfig
from langgraph.types import interrupt

from common.tracing import KIND_HTTP, span

from . import prompts
from .config import invoke_json
from .logger import logger
from .provider import _safe_song_id, get_provider
from .settings import get_graph_settings
from .state import REVIEW_PASS, REVIEW_REJECT, MusicState
from .title import canonical_title, check_title, normalize_title

SECTION_LABELS: dict[str, str] = {
    "intro": "前奏",
    "verse_1": "主歌 1",
    "verse_2": "主歌 2",
    "pre_chorus_1": "预副歌 1",
    "pre_chorus_2": "预副歌 2",
    "chorus_1": "副歌 1",
    "chorus_2": "副歌 2",
    "bridge": "桥段",
    "final_chorus": "最终副歌",
    "outro": "尾奏",
}


def flatten_lyrics(value: Any) -> str:
    """把分段歌词 dict 拍平成可展示文本；已是字符串则原样返回。"""
    if isinstance(value, str):
        return value
    if not isinstance(value, dict):
        return ""
    return "\n\n".join(
        f"[{SECTION_LABELS.get(key, key)}]\n{text}"
        for key, text in value.items()
        if isinstance(text, str) and text.strip()
    )


def _original_request(planning: dict[str, Any]) -> str:
    try:
        return str(planning["input_summary"]["original_request"])
    except (KeyError, TypeError) as exc:
        raise ValueError("第一阶段缺少 input_summary.original_request") from exc


def _parse_review_answer(answer: object) -> str:
    """解析审核答复；非法值一律 reject（fail-closed）。"""
    if isinstance(answer, dict):
        decision = str(answer.get("decision", "")).strip().lower()
    else:
        decision = str(answer or "").strip().lower()
    if decision not in (REVIEW_PASS, REVIEW_REJECT):
        return REVIEW_REJECT
    return decision


def _dumps(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, indent=2)


# --------------------------------------------------------------------------- #
# 节点函数
# --------------------------------------------------------------------------- #

def planning(state: MusicState) -> MusicState:
    """阶段1：音乐创作需求解析与歌曲策划。"""
    user_input = (state.get("user_input") or "").strip()
    if not user_input:
        raise ValueError("用户创作需求不能为空")
    system, user = prompts.get_stage_prompt("planning", original_request=user_input)
    result = invoke_json(
        system, user, stage="planning", temperature=0.7, original_request=user_input
    )
    if result.get("stage") != "PLANNING":
        raise ValueError("模型返回的阶段标识不正确（期望 PLANNING）")
    if not result.get("creation_spec"):
        raise ValueError("模型没有返回歌曲策划内容")
    # 权威标题只在这里确定一次：用户显式给了就用用户的，否则用策划阶段推断的。
    # 之后所有节点只读 state.title，不再由模型重新决定标题。
    canonical = canonical_title({"title": state.get("title"), "planning": result})
    if not canonical:
        raise ValueError("歌曲策划缺少标题")
    title_field = ((result.get("creation_spec") or {}).get("basic") or {}).get("title")
    if isinstance(title_field, dict):
        title_field["value"] = canonical
        if normalize_title(state.get("title")):
            title_field["source"] = "user"
    logger.info(f"[planning] 歌曲策划完成，权威标题：{canonical}")
    return {"planning": result, "title": canonical}


def lyrics(state: MusicState) -> MusicState:
    """阶段2：根据策划创作完整原创歌词。"""
    plan = state.get("planning") or {}
    if not plan.get("creation_spec"):
        raise ValueError("第一阶段缺少歌曲策划内容")
    original = _original_request(plan)
    system, user = prompts.get_stage_prompt(
        "lyrics", original_request=original, creation_spec=plan["creation_spec"]
    )
    result = invoke_json(
        system, user, stage="lyrics", temperature=0.8,
        original_request=original, title=state.get("title") or "无名之歌",
    )
    if result.get("stage") != "LYRICS":
        raise ValueError("模型返回的阶段标识不正确（期望 LYRICS）")
    song = result.get("song")
    if not isinstance(song, dict) or not song.get("lyrics"):
        raise ValueError("模型返回的歌词为空")
    expected = canonical_title(state)
    check_title(expected, song.get("title"), node="lyrics")
    song["title"] = expected
    logger.info("[lyrics] 歌词创作完成")
    return {"lyrics": result}


def polish(state: MusicState) -> MusicState:
    """阶段3：歌词润色与旋律演唱设计。"""
    plan = state.get("planning") or {}
    stage2 = state.get("lyrics") or {}
    if not plan.get("creation_spec"):
        raise ValueError("第一阶段缺少歌曲策划内容")
    if not isinstance(stage2.get("song"), dict):
        raise ValueError("第二阶段缺少歌曲内容")
    song = stage2["song"]
    if not song.get("lyrics"):
        raise ValueError("待润色的歌词为空")
    original = _original_request(plan)
    system, user = prompts.get_stage_prompt(
        "polish",
        original_request=original,
        creation_spec=_dumps(plan["creation_spec"]),
        song=_dumps(song),
    )
    result = invoke_json(
        system, user, stage="polish", temperature=0.7,
        original_request=original, title=song.get("title") or "无名之歌",
    )
    if result.get("stage") != "LYRICS":
        raise ValueError("模型返回的阶段标识不正确（期望 LYRICS）")
    polished = result.get("song")
    if not isinstance(polished, dict) or not polished.get("lyrics"):
        raise ValueError("润色后的歌词为空")
    expected = canonical_title(state)
    check_title(expected, polished.get("title"), node="polish")
    polished["title"] = expected
    logger.info("[polish] 歌词润色与旋律设计完成")
    return {"polished": result}


def human_review(state: MusicState) -> MusicState:
    """可选 HITL：生成音频前让人工确认歌词，避免浪费生成额度。

    need_review=False 时直接通过（与原后端全自动行为一致）。
    True 时用 interrupt 暂停，调用方用 Command(resume={"decision": "pass|reject"})
    恢复；reject 直接结束工作流。
    """
    if not state.get("need_review", False):
        return {"review_decision": REVIEW_PASS, "review_suggest": ""}
    song = (state.get("polished") or {}).get("song") or {}
    content = (
        f"歌曲：{song.get('title') or state.get('title') or '无名之歌'}\n\n"
        f"{flatten_lyrics(song.get('lyrics'))}"
    )
    logger.info("=" * 50)
    logger.info("【歌词待确认】\n" + content)
    logger.info("=" * 50)
    answer = interrupt({
        "stage": "review",
        "title": "歌词确认",
        "content": content,
        "options": ["pass", "reject"],
    })
    decision = _parse_review_answer(answer)
    suggest = str(answer.get("suggest", "") or "").strip() if isinstance(answer, dict) else ""
    logger.info(f"[human_review] 审核结果：{decision}")
    return {"review_decision": decision, "review_suggest": suggest}


def music_prompt(state: MusicState) -> MusicState:
    """阶段4：生成 ACE-Step 制作方案（英文 style / 时长 / 目标模型）。"""
    settings = get_graph_settings()
    plan = state.get("planning") or {}
    polished = state.get("polished") or {}
    spec = plan.get("creation_spec") or {}
    song = polished.get("song") or {}
    if not song.get("lyrics"):
        raise ValueError("最终歌词为空，无法生成音乐方案")
    canonical = canonical_title(state)

    model_name = settings.MUSIC_MODEL
    system, user = prompts.get_stage_prompt(
        "music_prompt",
        target_model=model_name,
        original_request=_original_request(plan),
        music_spec=_dumps(spec.get("music", {})),
        lyrics_direction=_dumps(spec.get("lyrics_direction", {})),
        title=canonical,
        final_lyrics=_dumps(song["lyrics"]),
        vocal_melody_design=_dumps(song.get("vocal_melody_design", {})),
    )
    result = invoke_json(
        system, user, stage="music_prompt", temperature=0.7,
        target_model=model_name, title=canonical,
        original_request=_original_request(plan),
    )
    if result.get("target_model") != model_name:
        raise ValueError("目标模型不匹配")
    result_song = result.get("song")
    check_title(canonical, (result_song or {}).get("title"), node="music_prompt")
    if isinstance(result_song, dict):
        result_song["title"] = canonical
    logger.info("[music_prompt] 音乐制作方案完成")
    return {"music_plan": result}


def _resolve_work_dir(
    state: MusicState, config: Optional[RunnableConfig]
) -> tuple[str, str, Path]:
    """解析本次音频产物目录，返回 (thread_key, run_key, 完整路径)。

    两级隔离：
        thread_id  会话维度，便于按 thread 归档/清理；
        run_id     执行维度（Aegra 每次 run 注入，唯一），保证同一 thread
                   多次 run 即使参数不同也不会撞 music_task.json 的指纹检查。

    路径形态：<output_dir>/<thread_id>/<run_id>/music，容器内即
    /app/data/music/outputs/<thread_id>/<run_id>/music。

    降级：本地 CLI / worker 的 config 只有 thread_id，没有 run_id，此时生成
    一次性 12 位标识，保证每次执行仍然隔离；实际使用的键可从
    music_result.run_key 拿到。
    """
    configurable = (config or {}).get("configurable") if isinstance(config, dict) else None
    thread_id = str((configurable or {}).get("thread_id") or "").strip()
    run_id = str((configurable or {}).get("run_id") or "").strip()
    thread_key = _safe_song_id(thread_id or state.get("song_id"))
    if thread_key == "unknown":
        logger.warning(
            "[music_generation] 既无 thread_id 也无 song_id，产物写入 unknown/ 目录"
        )
    if run_id:
        run_key = _safe_song_id(run_id)
    else:
        run_key = uuid.uuid4().hex[:12]
        logger.warning(
            "[music_generation] config 未提供 run_id，本次产物使用随机 run_key="
            f"{run_key}（本地 CLI / worker 路径属正常；Aegra 路径会注入 run_id）"
        )
    return thread_key, run_key, get_graph_settings().output_dir / thread_key / run_key / "music"


def music_generation(
    state: MusicState, config: Optional[RunnableConfig] = None
) -> MusicState:
    """阶段5：按制作方案调用音乐接口并下载音频。"""
    plan = state.get("music_plan") or {}
    # 最终产物也只引用权威标题；兼容历史 checkpoint 里未回填 state.title 的场景
    title = canonical_title(state) or str(plan["song"]["title"])
    style = plan["music_prompts"]["style"]
    duration = int(plan["ace_music_settings"]["duration_seconds"])
    lyrics = "[Instrumental]" if state.get("instrumental") else flatten_lyrics(plan["song"]["lyrics"])
    thread_key, run_key, work_dir = _resolve_work_dir(state, config)
    logger.info(
        f"[music_generation] 生成歌曲《{title}》（{duration} 秒）-> {work_dir} "
        f"(thread={thread_key}, run={run_key})"
    )
    # 外部接口是整条链路最慢、最容易失败的一步，单独一个 span 便于在 trace 里
    # 一眼看出"是模型慢还是音乐生成慢"。未启用追踪时是零开销的空实现。
    with span(
        "ace_step.generate",
        kind=KIND_HTTP,
        **{
            "music.model": get_graph_settings().MUSIC_MODEL,
            "music.duration": duration,
            "music.work_dir": str(work_dir),
            "music.thread_key": thread_key,
            "music.run_key": run_key,
        },
    ) as trace_span:
        # 外部接口的入参/出参是排障最需要看的东西（歌词、风格、任务号、产物路径），
        # 单独落到 IO 上，避免只看到耗时看不到"发过去的是什么"。
        trace_span.set_inputs(
            {"prompt": style, "lyrics": lyrics, "duration": duration}
        )
        result = get_provider().generate(
            prompt=style, lyrics=lyrics, duration=duration, work_dir=work_dir
        )
        trace_span.set_attributes(
            {
                "music.task_id": result.get("task_id", ""),
                "music.status": result.get("status", ""),
            }
        )
        trace_span.set_outputs(result)
    return {
        "music_result": {
            **result,
            "title": title,
            "prompt": style,
            "duration": duration,
            "output_key": run_key,
            "thread_key": thread_key,
            "run_key": run_key,
            "output_dir": str(work_dir),
        }
    }
