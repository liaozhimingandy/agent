"""工作流节点函数：从原 app/article/llm.py 原样迁移，业务逻辑零改动。

只负责状态更新（输入 state -> 输出增量），节点间流转（普通边/条件边/
审核路由）见 edges.py；不依赖 FastAPI、不读 HTTP Request、不在全局
变量存任务状态。

节点清单（与 builder.py 的图装配一一对应）：
    generate_outline         生成大纲
    human_review_outline     人工审核大纲（HITL interrupt 断点）
    re_generate_outline      按人工意见重写大纲
    generate_draft           生成母稿
    generate_multi_platform  多平台改写（JSON 输出）
    auto_check               自动质检（幻觉/风险）
    human_final_review       人工终审（第二个 HITL interrupt 断点）

提示词内置在图包 graph/prompts/<func>/{system,user}.md，经 prompts.py 加载；
LLM 调用统一走 config.invoke（公共 LLMInvoker 负责重试与 JSON 解析），生成稿件的行为与重构前完全一致。
"""

from concurrent.futures import ThreadPoolExecutor, as_completed

from langgraph.types import interrupt  # HITL 审核断点（节点函数内直接调用）

from .logger import logger
from . import prompts
from .config import invoke, invoke_json
from .state import REVIEW_MODIFY, REVIEW_PASS, REVIEW_REJECT, ArticleState

_PROMPT_FUNCS = {
    "outline": "outline",               # 生成大纲
    "regen_outline": "outline_revise",  # 按人工意见修订大纲
    "draft": "draft",                   # 生成母稿
    "multi_platform": "multi_platform", # 多平台改编
    "check": "check",                   # 自动质检
}


def _call(func: str, state: ArticleState) -> str:
    """取 system 提示词 + 安全渲染 user 模板后调用 LLM。"""
    system = prompts.get_prompt(func, "system")
    return invoke(system, prompts.render(func, state))


# LLM 调用统一走 config.invoke（common.llm.LLMInvoker：懒加载 + 重试）。

def _parse_review_answer(answer: object) -> tuple[str, str]:
    """把 resume 传入的审核答复解析为 (decision, suggest)。

    结构化来源（前端 API）传 dict：{"decision": "modify", "suggest": "..."}；
    CLI 兼容纯字符串："pass" / "modify" / "reject"。
    任何非法值一律按 reject 处理（fail-closed），避免误放行。
    """
    if isinstance(answer, dict):
        decision = str(answer.get("decision", "")).strip().lower()
        suggest = str(answer.get("suggest", "") or "").strip()
    else:
        decision = str(answer or "").strip().lower()
        suggest = ""
    if decision not in (REVIEW_PASS, REVIEW_MODIFY, REVIEW_REJECT):
        decision = REVIEW_REJECT
    # 终审只允许 pass/reject：modify 的降级在 human_final_review 节点内做
    return decision, suggest


# --------------------------------------------------------------------------- #
# 节点函数（原样迁移）
# --------------------------------------------------------------------------- #

def generate_outline(state: ArticleState) -> ArticleState:
    """节点1：生成写作大纲"""
    return {"outline": _call(_PROMPT_FUNCS["outline"], state)}


def human_review_outline(state: ArticleState) -> ArticleState:
    """节点2：人工审核大纲（HITL断点，LangGraph interrupt 暂停）。

    interrupt() 会把 value 原样交给调用方（API/CLI），工作流在此挂起；
    调用方用 Command(resume={"decision":..., "suggest":...}) 恢复时，
    interrupt() 的返回值就是 resume 传入的对象，节点据此产出 state 更新。
    这样审核交互从「服务端 stdin」解耦为「前端/CLI 提交决定」。

    need_review=False（全局配置 ARTICLE_HITL_ENABLED=False 或请求指定）时
    跳过人工审核，大纲自动通过——审核是可配置项而非硬性流程。
    """
    logger.info("=" * 50)
    logger.info("【大纲待审核】")
    logger.info(state["outline"])
    logger.info("=" * 50)
    if not state.get("need_review", True):
        logger.info("人工审核已关闭（need_review=false），大纲自动通过")
        return {"outline_review": REVIEW_PASS, "modify_suggest": ""}
    answer = interrupt({
        "stage": "outline",
        "title": "大纲审核",
        "content": state["outline"],
        "options": ["pass", "modify", "reject"],
    })
    decision, suggest = _parse_review_answer(answer)
    return {"outline_review": decision, "modify_suggest": suggest}


def re_generate_outline(state: ArticleState) -> ArticleState:
    """根据人工意见重写大纲"""
    return {
        "outline": _call(_PROMPT_FUNCS["regen_outline"], state),
        "outline_review": "",   # 清空，回到人工审核再次确认
        "modify_suggest": "",
    }


def generate_draft(state: ArticleState) -> ArticleState:
    """节点3：生成母稿（主稿）"""
    return {"draft": _call(_PROMPT_FUNCS["draft"], state)}


# 多平台字段：每个字段单独一次调用，并发执行。
# 为什么拆开：网关的 aim-1 是推理模型，reasoning_content 也计入 max_tokens。
# 一次要求 7 个平台（6000+ 字）时，16384 的额度会被推理吃光，content 直接为空
# （实测 finish_reason=length、reasoning_tokens=16383）。拆成 7 次短调用后，
# 单次输出只有 300-2000 字，额度够用，且并发后总耗时反而更短。
_PLATFORM_FIELDS = (
    "official", "baijia", "toutiao", "xiaohongshu", "script", "title_list", "cover_prompt",
)
# 并发上限：网关对同 key 并发有限流，4 路兼顾速度与稳定性
_PLATFORM_WORKERS = 4


def _generate_one_platform(field: str, system: str, base: str) -> tuple[str, object]:
    """生成单个平台版本；只接受含该字段的 JSON 对象。"""
    section = prompts.get_prompt("multi_platform", field)
    data = invoke_json(system, f"{base}\n\n{section}", stage=f"multi_platform/{field}")
    if field not in data:
        raise ValueError(f"返回 JSON 缺少字段 {field}：{list(data)[:5]}")
    return field, data[field]


def generate_multi_platform(state: ArticleState) -> ArticleState:
    """节点4：基于母稿衍生多平台版本（每平台一次调用，并发）。"""
    system = prompts.get_prompt("multi_platform", "system")
    base = prompts.render("multi_platform", state)

    results: dict[str, object] = {}
    errors: dict[str, Exception] = {}
    with ThreadPoolExecutor(max_workers=_PLATFORM_WORKERS) as pool:
        futures = {
            pool.submit(_generate_one_platform, field, system, base): field
            for field in _PLATFORM_FIELDS
        }
        for future in as_completed(futures):
            field = futures[future]
            try:
                key, value = future.result()
                results[key] = value
            except Exception as exc:  # 单平台失败不拖垮整条流水线
                errors[field] = exc
                logger.warning(f"[multi_platform] {field} 生成失败：{type(exc).__name__}: {exc}")

    if len(errors) == len(_PLATFORM_FIELDS):
        first = next(iter(errors.values()))
        raise RuntimeError(f"多平台版本全部生成失败：{type(first).__name__}: {first}")
    if errors:
        logger.warning(f"[multi_platform] 部分字段缺失：{sorted(errors)}，其余照常输出")

    # 固定顺序输出，缺失字段补空值，下游无需判空
    multi = {
        field: results.get(field, [] if field == "title_list" else "")
        for field in _PLATFORM_FIELDS
    }
    return {"multi_platform": multi}


def auto_check(state: ArticleState) -> ArticleState:
    """节点5：自动质检：幻觉校验、违规风险检查"""
    return {"check_report": _call(_PROMPT_FUNCS["check"], state)}


def human_final_review(state: ArticleState) -> ArticleState:
    """节点6：人工终审（第二个 HITL 断点，LangGraph interrupt 暂停）。

    need_review=False 时跳过终审，直接以质检后的母稿定稿。
    """
    logger.info("=" * 50)
    logger.info("【自动质检报告】")
    logger.info(state["check_report"])
    logger.info("【母稿】")
    logger.info(state["draft"])
    logger.info("=" * 50)
    if not state.get("need_review", True):
        logger.info("人工审核已关闭（need_review=false），终审自动通过")
        return {"final_review": REVIEW_PASS, "final_article": state["draft"]}
    answer = interrupt({
        "stage": "final",
        "title": "终审",
        # content 用 Markdown（质检报告 + 母稿正文）：前端审批卡按 Markdown
        # 渲染，用户看到可读的文章内容而非 JSON 串；结构化字段仍留在
        # state（final_article/multi_platform）供后续节点与落库使用
        "content": (
            "## 质检报告\n\n"
            f"{state['check_report']}\n\n"
            "---\n\n"
            "## 母稿\n\n"
            f"{state['draft']}"
        ),
        "options": ["pass", "reject"],
    })
    decision, _ = _parse_review_answer(answer)
    if decision == REVIEW_MODIFY:
        # 终审只允许 pass/reject；modify 在终审阶段无意义，按 fail-closed 降级为 reject
        decision = REVIEW_REJECT
    # 终审 pass 才定稿；reject 留空 final_article，仍落库供回溯
    final_article = state["draft"] if decision == REVIEW_PASS else ""
    return {"final_review": decision, "final_article": final_article}
