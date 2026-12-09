"""歌曲标题一致性的单元测试 + 工作流回归测试。

不引入 pytest，用标准库 unittest 运行：

    PYTHONPATH=agent python -m unittest discover -s tests -v

覆盖需求 P5 的 12 项：书名号/引号/全角半角/Unicode 兼容/空白/真实修改/
完全不同/附加副标题/空标题/music_prompt 正常通过/多次执行标题稳定。
"""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "agent"))

from langgraph.checkpoint.memory import MemorySaver  # noqa: E402

from common.builder import GraphBuilder  # noqa: E402
from music import nodes as music_nodes  # noqa: E402
from music.edges import wire_edges  # noqa: E402
from music.settings import get_graph_settings  # noqa: E402
from music.state import MusicState  # noqa: E402
from music.title import (  # noqa: E402
    TitleMismatchError,
    canonical_title,
    check_title,
    normalize_title,
)

NODE = "unit_test"


def _check(expected: str, actual: str) -> str:
    try:
        return check_title(expected, actual, node=NODE).status
    except TitleMismatchError as exc:
        return exc.status  # type: ignore[return-value]


class NormalizeTitleTests(unittest.TestCase):
    """标题规范化：只消格式壳，不放过真实内容变化。"""

    def test_01_cjk_book_title_marks(self) -> None:
        self.assertEqual(_check("《南城恋意》", "南城恋意"), "format_only")
        self.assertEqual(_check("南城恋意", "《南城恋意》"), "format_only")
        self.assertEqual(normalize_title("《南城恋意》"), "南城恋意")

    def test_02_cjk_quotes(self) -> None:
        self.assertEqual(_check("「南城恋意」", "南城恋意"), "format_only")
        self.assertEqual(_check("『南城恋意』", "南城恋意"), "format_only")
        self.assertEqual(_check("「《南城恋意》」", "南城恋意"), "format_only")

    def test_03_ascii_and_curly_quotes(self) -> None:
        self.assertEqual(_check('"南城恋意"', "南城恋意"), "format_only")
        self.assertEqual(_check("“南城恋意”", "南城恋意"), "format_only")
        self.assertEqual(_check("'南城恋意'", "南城恋意"), "format_only")

    def test_04_fullwidth_halfwidth(self) -> None:
        # ＡＢＣ 与全角空格经 NFKC 归一；中文内容不变
        self.assertEqual(_check("ＡＢＣ 南城恋意", "ABC　南城恋意"), "format_only")
        # 全角括号经 NFKC 后半角化，再作为成对包装剥离
        self.assertEqual(normalize_title("（南城恋意）"), "南城恋意")

    def test_05_unicode_compatibility(self) -> None:
        # K（Kelvin 符号）-> K，ｍ（全角）-> m
        self.assertEqual(_check("Km 南城恋意", "Kｍ 南城恋意"), "format_only")

    def test_06_surrounding_whitespace(self) -> None:
        self.assertEqual(_check("  南城恋意  ", "南城恋意"), "format_only")
        self.assertEqual(_check("　南城恋意　", "南城恋意"), "format_only")

    def test_07_one_character_changed(self) -> None:
        self.assertEqual(_check("南城恋意", "南城恋情"), "changed")

    def test_08_completely_different(self) -> None:
        self.assertEqual(_check("南城恋意", "北国雪"), "changed")

    def test_09_appended_subtitle(self) -> None:
        # 括号在中间，不是外层包装，必须判为真实修改
        self.assertEqual(_check("南城恋意", "南城恋意（完整版）"), "changed")
        self.assertEqual(_check("南城恋意", "南城恋意 - 完整版"), "changed")

    def test_10_empty_title(self) -> None:
        self.assertEqual(_check("南城恋意", ""), "missing")
        self.assertEqual(_check("", "南城恋意"), "missing")

    def test_11_exact_match(self) -> None:
        self.assertEqual(_check("南城恋意", "南城恋意"), "exact")

    def test_12_error_message_fields(self) -> None:
        with self.assertRaises(TitleMismatchError) as caught:
            check_title("南城恋意", "南城恋情", node="music_prompt")
        exc = caught.exception
        self.assertEqual(exc.node, "music_prompt")
        self.assertEqual(exc.expected_title, "南城恋意")
        self.assertEqual(exc.actual_title, "南城恋情")
        self.assertEqual(exc.normalized_expected, "南城恋意")
        self.assertEqual(exc.normalized_actual, "南城恋情")
        for field in (
            "expected_title", "actual_title", "normalized_expected",
            "normalized_actual", "node",
        ):
            self.assertIn(field, str(exc))

    def test_13_no_fuzzy_match(self) -> None:
        # 相似度高但内容不同，一律不通过
        for actual in ("南城恋", "南城恋意啊", "恋意南城", "南城恋意2"):
            self.assertEqual(_check("南城恋意", actual), "changed")


class _FakeProvider:
    def generate(self, **kwargs):
        return {"task_id": "local-test", "status": "completed", "audio_path": ""}


def _fake_invoke_json(mp_title: str = "南城恋意"):
    """模拟四个阶段的输出：lyrics 用书名号，music_prompt 不带。"""

    def fake(system, user, *, stage, temperature=None, **hints):
        if stage == "planning":
            return {
                "stage": "PLANNING",
                "status": "ready",
                "input_summary": {"original_request": "写一首歌", "interpreted_intent": "爱情"},
                "creation_spec": {
                    "basic": {"title": {"value": "南城恋意", "source": "ai_inferred"}},
                    "music": {},
                    "lyrics_direction": {},
                },
            }
        lyrics = {"verse_1": "风轻轻吹过窗台"}
        if stage == "lyrics":
            return {"stage": "LYRICS", "status": "completed",
                    "song": {"title": "《南城恋意》", "lyrics": lyrics}}
        if stage == "polish":
            return {"stage": "LYRICS", "status": "completed",
                    "song": {"title": "《南城恋意》", "lyrics": lyrics,
                             "vocal_melody_design": {}}}
        if stage == "music_prompt":
            return {
                "target_model": get_graph_settings().MUSIC_MODEL,
                "song": {"title": mp_title, "lyrics": lyrics},
                "music_prompts": {"style": "Mandarin pop"},
                "ace_music_settings": {"duration_seconds": 30},
            }
        raise AssertionError(f"unexpected stage: {stage}")

    return fake


def _build_graph():
    return GraphBuilder(
        state_schema=MusicState,
        nodes=(
            ("planning", music_nodes.planning),
            ("lyrics", music_nodes.lyrics),
            ("polish", music_nodes.polish),
            ("human_review", music_nodes.human_review),
            ("music_prompt", music_nodes.music_prompt),
            ("music_generation", music_nodes.music_generation),
        ),
        wire_edges=wire_edges,
        get_checkpointer=lambda: None,
    ).build_graph(checkpointer=MemorySaver())


def _initial_state() -> dict:
    return {
        "song_id": "", "user_input": "写一首歌", "title": "",
        "instrumental": False, "need_review": False,
        "planning": {}, "lyrics": {}, "polished": {}, "music_plan": {},
        "review_decision": "", "review_suggest": "", "music_result": {},
    }


class MusicWorkflowTitleTests(unittest.TestCase):
    """完整工作流回归：格式差异不打断流程，真实修改仍被拦下。"""

    def _run(self, *, mp_title: str = "南城恋意", thread_id: str = "thread-a"):
        with tempfile.TemporaryDirectory() as tmp:
            with patch.object(music_nodes, "invoke_json",
                              side_effect=_fake_invoke_json(mp_title)), \
                 patch.object(music_nodes, "get_provider",
                              return_value=_FakeProvider()), \
                 patch.object(music_nodes, "_resolve_work_dir",
                              return_value=(thread_id, "run-1", Path(tmp))):
                return _build_graph().invoke(
                    _initial_state(),
                    config={"configurable": {"thread_id": thread_id}},
                )

    def test_11_music_prompt_unmodified_passes(self) -> None:
        # lyrics 输出《南城恋意》、music_prompt 输出南城恋意 —— 原始报错案例
        result = self._run()
        self.assertEqual(result["title"], "南城恋意")
        self.assertEqual(result["lyrics"]["song"]["title"], "南城恋意")
        self.assertEqual(result["polished"]["song"]["title"], "南城恋意")
        self.assertEqual(result["music_plan"]["song"]["title"], "南城恋意")
        self.assertEqual(result["music_result"]["title"], "南城恋意")

    def test_12_repeated_runs_keep_title_stable(self) -> None:
        titles = [self._run(thread_id=f"thread-{i}")["title"] for i in range(3)]
        self.assertEqual(titles, ["南城恋意"] * 3)

    def test_13_real_title_change_still_fails(self) -> None:
        with self.assertRaises(TitleMismatchError) as caught:
            self._run(mp_title="南城恋情", thread_id="thread-bad")
        exc = caught.exception
        self.assertEqual(exc.node, "music_prompt")
        self.assertEqual(exc.normalized_expected, "南城恋意")
        self.assertEqual(exc.normalized_actual, "南城恋情")

    def test_14_user_title_takes_precedence(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state = _initial_state()
            state["title"] = "《南城恋意》"
            with patch.object(music_nodes, "invoke_json",
                              side_effect=_fake_invoke_json()), \
                 patch.object(music_nodes, "get_provider",
                              return_value=_FakeProvider()), \
                 patch.object(music_nodes, "_resolve_work_dir",
                              return_value=("thread-c", "run-c", Path(tmp))):
                result = _build_graph().invoke(
                    state, config={"configurable": {"thread_id": "thread-c"}}
                )
        self.assertEqual(result["title"], "南城恋意")
        self.assertEqual(result["music_result"]["title"], "南城恋意")

    def test_15_canonical_title_fallback(self) -> None:
        # 历史 checkpoint：state.title 为空但 planning 已有推断标题
        state = {"title": "", "planning": {
            "creation_spec": {"basic": {"title": {"value": "《南城恋意》"}}}
        }}
        self.assertEqual(canonical_title(state), "南城恋意")


if __name__ == "__main__":
    unittest.main(verbosity=2)
