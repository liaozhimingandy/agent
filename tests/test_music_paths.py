"""音乐产物路径隔离测试。

同一 thread_id 多次 run 时，产物按 run_id 分目录，避免 music_task.json
的指纹冲突误报；同一 run_id 重入仍复用目录（断点续跑能力保留）。

运行：

    PYTHONPATH=agent python -m unittest discover -s tests -v
"""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "agent"))

from music import nodes as music_nodes  # noqa: E402
from music import provider as music_provider  # noqa: E402


class _Resp:
    """最小 httpx 响应桩。"""

    text = ""

    def __init__(self, payload: dict) -> None:
        self._payload = payload

    @property
    def is_success(self) -> bool:
        return True

    def json(self) -> dict:
        return self._payload


class _Client:
    """最小 httpx Client 桩：提交返回 task_id，查询直接 SUCCEED。"""

    def __init__(self) -> None:
        self.submitted: list[dict] = []

    def __enter__(self) -> "_Client":
        return self

    def __exit__(self, *_args: object) -> bool:
        return False

    def post(self, _url: str, **kwargs: object) -> _Resp:
        payload = kwargs.get("json") or {}
        self.submitted.append(dict(payload))
        return _Resp({"task_id": f"task-{len(self.submitted)}"})

    def get(self, _url: str, **_kwargs: object) -> _Resp:
        return _Resp(
            {
                "task_status": "SUCCEED",
                "outputs": {"url": "https://cdn.example/song.mp3"},
            }
        )


class ResolveWorkDirTests(unittest.TestCase):
    """_resolve_work_dir 的两级键生成与降级。"""

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        patcher = patch.object(
            music_nodes,
            "get_graph_settings",
            return_value=SimpleNamespace(output_dir=self.base),
        )
        patcher.start()
        self.addCleanup(patcher.stop)

    def _resolve(
        self,
        *,
        thread_id: str | None = "th-1",
        run_id: str | None = "run-a",
        song_id: str = "",
    ) -> tuple[str, str, Path]:
        configurable: dict[str, str] = {}
        if thread_id is not None:
            configurable["thread_id"] = thread_id
        if run_id is not None:
            configurable["run_id"] = run_id
        return music_nodes._resolve_work_dir(
            {"song_id": song_id}, {"configurable": configurable}
        )

    def test_01_same_thread_different_run_isolated(self) -> None:
        t1, r1, p1 = self._resolve(run_id="run-a")
        t2, r2, p2 = self._resolve(run_id="run-b")
        self.assertEqual(t1, t2)
        self.assertEqual(r1, "run-a")
        self.assertEqual(r2, "run-b")
        self.assertEqual(p1, self.base / "th-1" / "run-a" / "music")
        self.assertEqual(p2, self.base / "th-1" / "run-b" / "music")
        self.assertNotEqual(p1, p2)

    def test_02_same_run_reuses_directory(self) -> None:
        first = self._resolve()
        second = self._resolve()
        self.assertEqual(first, second)

    def test_03_run_id_sanitized(self) -> None:
        _, key, path = self._resolve(run_id="  ../bad id:123  ")
        self.assertEqual(key, "bad-id-123")
        self.assertEqual(path, self.base / "th-1" / key / "music")

    def test_04_missing_run_id_generates_random_key(self) -> None:
        first = self._resolve(run_id=None)
        second = self._resolve(run_id=None)
        self.assertEqual(len(first[1]), 12)
        self.assertNotEqual(first[1], second[1])
        self.assertNotEqual(first[2], second[2])

    def test_05_thread_falls_back_to_song_id(self) -> None:
        key, _, path = self._resolve(thread_id=None, song_id="song-9")
        self.assertEqual(key, "song-9")
        self.assertEqual(path.parent.parent, self.base / "song-9")

    def test_06_no_ids_uses_unknown(self) -> None:
        key, _, path = self._resolve(thread_id=None, song_id="")
        self.assertEqual(key, "unknown")
        self.assertEqual(path, self.base / "unknown" / "run-a" / "music")


class ProviderFingerprintTests(unittest.TestCase):
    """同一 thread 不同 run 即使参数不同也不再冲突；同 run 内仍保护。"""

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        self.cfg = SimpleNamespace(
            MUSIC_API_BASE_URL="https://api.example",
            MUSIC_API_TOKEN="token",
            MUSIC_MODEL="test-model",
            MUSIC_POLL_INTERVAL=1,
            MUSIC_TIMEOUT=5,
            MUSIC_DOWNLOAD_TIMEOUT=5,
        )
        self.provider = music_provider.MusicProvider(self.cfg)

    def _generate(self, work_dir: Path, prompt: str, duration: int) -> dict:
        client = _Client()
        with (
            patch.object(music_provider.httpx2, "Client", return_value=client),
            patch.object(
                music_provider.MusicProvider,
                "_download",
                staticmethod(
                    lambda _client, _url, path: path.write_bytes(b"x" * 2048)
                ),
            ),
        ):
            return self.provider.generate(
                prompt=prompt,
                lyrics="[Instrumental]",
                duration=duration,
                work_dir=work_dir,
            )

    def test_07_different_runs_with_different_params_do_not_conflict(self) -> None:
        run_a = self.base / "th-1" / "run-a" / "music"
        run_b = self.base / "th-1" / "run-b" / "music"

        first = self._generate(run_a, "pop", 30)
        second = self._generate(run_b, "rock", 60)

        self.assertEqual(first["task_id"], "task-1")
        self.assertEqual(second["task_id"], "task-1")
        self.assertNotEqual(first["audio_path"], second["audio_path"])
        task_a = json.loads((run_a / music_provider.TASK_FILE).read_text("utf-8"))
        task_b = json.loads((run_b / music_provider.TASK_FILE).read_text("utf-8"))
        self.assertNotEqual(task_a["fingerprint"], task_b["fingerprint"])

    def test_08_same_run_with_different_params_still_rejected(self) -> None:
        work_dir = self.base / "th-1" / "run-a" / "music"
        self._generate(work_dir, "pop", 30)
        with self.assertRaises(RuntimeError) as caught:
            self._generate(work_dir, "rock", 60)
        self.assertIn("run_id", str(caught.exception))

    def test_09_same_run_with_same_params_reuses_task(self) -> None:
        work_dir = self.base / "th-1" / "run-a" / "music"
        first = self._generate(work_dir, "pop", 30)
        second = self._generate(work_dir, "pop", 30)
        self.assertEqual(first["task_id"], second["task_id"])
        self.assertEqual(first["audio_path"], second["audio_path"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
