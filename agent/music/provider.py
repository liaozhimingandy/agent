"""ACE-Step（ModelScope）音乐生成客户端，同步实现 + 离线 Mock。

节点按 article 架构保持同步，因此这里把原后端 music_provider.py 的异步
提交/轮询/下载改写为同步 httpx2 调用；保留四项关键约定：
    1. 参数指纹（model + prompt + lyrics + duration）写入 music_task.json；
    2. task_id 断点续跑，进程重启不重复提交；
    3. 已完成且音频文件存在直接返回；
    4. 下载失败只重下（generated 状态跳过轮询）。

健壮性要点：
    - song_id 白名单净化，杜绝路径遍历/任意文件覆盖；
    - task 文件原子写（临时文件 + os.replace），损坏 JSON 备份后重建；
    - completed 但音频丢失时按 audio_url 重下，不把状态回退成 generated；
    - 轮询指数退避 + 抖动，设置硬超时；
    - 下载走 .part 临时文件 + 原子 rename，校验最小体积；
    - 日志里的 URL 去掉 query（预签名 token 不进日志）。

音频产物写在 settings.output_dir/<thread_id>/<run_id>/music/ 下（无 thread_id
时退回 song_id，无 run_id 时用一次性随机键），容器内即
/app/data/music/outputs/<thread_id>/<run_id>/music/。run_id 由 Aegra 每次执行
注入，保证同一 thread 多次 run 互不冲突。
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import random
import re
import struct
import time
import uuid
import wave
from functools import lru_cache
from pathlib import Path
from typing import Any
from urllib.parse import urlparse, urlunparse

import httpx2

from .logger import logger
from .settings import get_graph_settings

TASK_FILE = "music_task.json"
FINAL_AUDIO_NAME = "final_song"
_SAFE_ID = re.compile(r"[^A-Za-z0-9_-]")
_MIN_AUDIO_BYTES = 1024  # 小于此值视为错误页/空响应


def _safe_song_id(song_id: str | None) -> str:
    """把目录键（thread_id / run_id / song_id）净化为安全目录名（白名单 + 长度限制）。"""
    cleaned = _SAFE_ID.sub("-", (song_id or "").strip())[:64].strip("-")
    return cleaned or "unknown"


def _redact_url(url: str | None) -> str:
    """日志用：去掉 query/fragment，避免预签名 token 泄露。"""
    if not url:
        return ""
    parsed = urlparse(url)
    return urlunparse(parsed._replace(query="", fragment=""))


def _save_task(path: Path, task: dict[str, Any]) -> None:
    """原子写：先写同目录临时文件再 os.replace，避免半截 JSON。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + f".tmp.{uuid.uuid4().hex}")
    try:
        tmp.write_text(
            json.dumps(task, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        os.replace(tmp, path)
    finally:
        if tmp.exists():
            tmp.unlink(missing_ok=True)


def _load_task(path: Path) -> dict[str, Any] | None:
    """读取 task；损坏文件备份后返回 None（让调用方重新提交），不让整图崩溃。"""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except (OSError, json.JSONDecodeError, ValueError) as exc:
        backup = path.with_name(path.name + f".corrupt.{uuid.uuid4().hex[:8]}")
        try:
            os.replace(path, backup)
            logger.warning(f"[music] 任务文件损坏，已备份到 {backup.name}：{exc}")
        except OSError:
            logger.warning(f"[music] 任务文件损坏且无法备份：{exc}")
        return None


def _result(task: dict[str, Any], audio_path: Path, duration: int) -> dict[str, Any]:
    return {
        "task_id": task["task_id"],
        "model": task["model"],
        "status": "completed",
        "audio_url": task["audio_url"],
        "audio_path": str(audio_path),
        "duration": duration,
    }


class MusicProvider:
    """真实音乐生成客户端：提交异步任务 -> 轮询 -> 下载音频。"""

    def __init__(self, config: Any = None) -> None:
        cfg = config or get_graph_settings()
        self.base_url = cfg.MUSIC_API_BASE_URL.rstrip("/")
        self.token = cfg.MUSIC_API_TOKEN
        self.model = cfg.MUSIC_MODEL
        self.poll_interval = max(1, int(cfg.MUSIC_POLL_INTERVAL))
        self.timeout = max(1, int(cfg.MUSIC_TIMEOUT))
        self.download_timeout = cfg.MUSIC_DOWNLOAD_TIMEOUT

    def generate(
        self, *, prompt: str, lyrics: str, duration: int, work_dir: Path
    ) -> dict[str, Any]:
        """生成音频并返回结果（含本地 audio_path）。"""
        if not self.token:
            raise RuntimeError("未配置 MUSIC_API_TOKEN，请在环境变量或 .env 中填写")
        if not prompt or not prompt.strip():
            raise ValueError("音乐描述 prompt 不能为空")
        if not lyrics or not lyrics.strip():
            raise ValueError("歌词 lyrics 不能为空")
        if not isinstance(duration, (int, float)) or not 1 <= duration <= 300:
            raise ValueError("音乐时长 duration 必须在 1-300 秒之间")

        duration = int(duration)
        work_dir = Path(work_dir)
        work_dir.mkdir(parents=True, exist_ok=True)
        task_path = work_dir / TASK_FILE
        fingerprint_data = {
            "model": self.model,
            "prompt": prompt,
            "lyrics": lyrics,
            "duration": duration,
        }
        fingerprint = hashlib.sha256(
            json.dumps(fingerprint_data, ensure_ascii=False, sort_keys=True).encode("utf-8")
        ).hexdigest()

        task = _load_task(task_path) if task_path.is_file() else None
        if task is not None:
            if task.get("fingerprint") != fingerprint:
                raise RuntimeError(
                    "当前 run 目录已存在其他参数的生成记录（run_id 相同但参数发生变化），"
                    "请使用新的 run_id 重新执行"
                )
            if task.get("status") == "completed":
                audio_path = Path(task.get("audio_path") or "")
                if audio_path.is_file() and audio_path.stat().st_size >= _MIN_AUDIO_BYTES:
                    logger.info(f"[music] 复用已完成任务：{task.get('task_id')}")
                    return _result(task, audio_path, duration)
                # completed 但音频丢失：保留 completed 状态，按已存 URL 重下。
                if task.get("audio_url"):
                    logger.warning("[music] 已完成任务音频缺失，尝试按原 URL 重下")
                else:
                    task["status"] = "submitted"  # 无 URL 只能重新查询任务

        headers = {"Authorization": f"Bearer {self.token}", "Content-Type": "application/json"}
        with httpx2.Client(timeout=60.0) as client:
            if task is None:
                logger.info(f"[music] 提交音乐生成任务，模型={self.model}，时长={duration}s")
                response = client.post(
                    f"{self.base_url}/v1/audios/generations",
                    headers={**headers, "X-ModelScope-Async-Mode": "true"},
                    json={"model": self.model, "prompt": prompt, "lyrics": lyrics, "duration": duration},
                )
                if not response.is_success:
                    raise RuntimeError(
                        f"音乐任务提交失败：HTTP {response.status_code}，{response.text[:200]}"
                    )
                submitted = response.json()
                if submitted.get("status") == "FAILED":
                    raise RuntimeError(f"音乐任务提交失败：{submitted}")
                task_id = submitted.get("task_id")
                if not task_id:
                    raise RuntimeError(f"接口未返回 task_id：{submitted}")
                task = {
                    "fingerprint": fingerprint,
                    "task_id": task_id,
                    "model": self.model,
                    "status": "submitted",
                    "audio_url": None,
                    "audio_path": None,
                    "duration": duration,
                }
                _save_task(task_path, task)
            elif task.get("status") == "failed":
                raise RuntimeError(f"上一次音乐生成失败（任务 {task.get('task_id')}）")
            else:
                logger.info(f"[music] 恢复已有音乐任务：{task.get('task_id')}")

            task_id = task["task_id"]
            if task.get("status") not in ("generated", "completed"):
                self._poll_until_ready(client, task, task_path, headers, task_id)
            elif not task.get("audio_url"):
                # generated/completed 但无 URL：重新查询补齐
                self._poll_until_ready(client, task, task_path, headers, task_id, force=True)

            audio_url = task["audio_url"]
            suffix = Path(urlparse(audio_url).path).suffix
            if suffix.lower() not in (".mp3", ".wav", ".m4a", ".flac", ".ogg", ".aac"):
                suffix = ".audio"
            output_path = work_dir / f"{FINAL_AUDIO_NAME}{suffix}"
            if not output_path.is_file() or output_path.stat().st_size < _MIN_AUDIO_BYTES:
                self._download(client, audio_url, output_path)
            task.update(status="completed", audio_path=str(output_path))
            _save_task(task_path, task)
            return _result(task, output_path, duration)

    def _poll_until_ready(
        self,
        client: httpx2.Client,
        task: dict[str, Any],
        task_path: Path,
        headers: dict[str, str],
        task_id: str,
        *,
        force: bool = False,
    ) -> None:
        """轮询任务直到 SUCCEED，写入 audio_url 并落盘。"""
        started = time.monotonic()
        interval = self.poll_interval
        last_status: str | None = None
        while True:
            response = client.get(
                f"{self.base_url}/v1/tasks/{task_id}",
                headers={**headers, "X-ModelScope-Task-Type": "audio_generation"},
            )
            if not response.is_success:
                raise RuntimeError(
                    f"查询音乐任务失败：HTTP {response.status_code}，{response.text[:200]}"
                )
            polled = response.json()
            status = polled.get("task_status")
            if status == "SUCCEED":
                audio_url = (polled.get("outputs") or {}).get("url")
                if not audio_url:
                    raise RuntimeError(f"任务成功但未返回音频地址：{polled}")
                task.update(status="generated", audio_url=audio_url)
                _save_task(task_path, task)
                return
            if status == "FAILED":
                task.update(status="failed", error=polled)
                _save_task(task_path, task)
                raise RuntimeError(f"音乐生成失败：{polled}")
            if time.monotonic() - started >= self.timeout:
                # 不改状态，下次可用同一 run_id 目录继续轮询
                raise TimeoutError(f"等待音乐生成超时（任务 {task_id}）")
            if status != last_status:
                logger.info(f"[music] 任务状态：{status}")
                last_status = status
            # 指数退避 + 抖动，封顶 30s
            time.sleep(interval + random.uniform(0, interval * 0.2))
            interval = min(interval * 1.5, 30.0)

    @staticmethod
    def _download(client: httpx2.Client, audio_url: str, output_path: Path) -> None:
        """流式下载到 .part 临时文件，校验体积后原子 rename。"""
        logger.info(f"[music] 下载音频：{_redact_url(audio_url)}")
        output_path.parent.mkdir(parents=True, exist_ok=True)
        part = output_path.with_name(output_path.name + f".part.{uuid.uuid4().hex[:8]}")
        try:
            with client.stream("GET", audio_url, timeout=None) as download:
                download.raise_for_status()
                with part.open("wb") as handle:
                    for chunk in download.iter_bytes(chunk_size=1024 * 1024):
                        if chunk:
                            handle.write(chunk)
            if part.stat().st_size < _MIN_AUDIO_BYTES:
                raise RuntimeError(f"下载的音频文件过小（{part.stat().st_size} 字节）")
            os.replace(part, output_path)
        finally:
            if part.exists():
                part.unlink(missing_ok=True)


class MockMusicProvider:
    """离线演示：合成一段 8 秒 WAV，不产生任何网络请求。"""

    model = "mock-music"

    @staticmethod
    def _synth_sync(audio_path: Path) -> None:
        sample_rate = 11025
        seconds = 8
        with wave.open(str(audio_path), "wb") as wav:
            wav.setnchannels(1)
            wav.setsampwidth(2)
            wav.setframerate(sample_rate)
            frames = bytearray()
            for index in range(sample_rate * seconds):
                t = index / sample_rate
                fade = min(1.0, t * 2, (seconds - t) * 2)
                value = sum(
                    math.sin(2 * math.pi * 220 * ratio * t) / (i + 1)
                    for i, ratio in enumerate((1, 1.25, 1.5))
                )
                frames.extend(struct.pack("<h", int(value * fade * 8000)))
            wav.writeframes(bytes(frames))

    def generate(
        self, *, prompt: str, lyrics: str, duration: int, work_dir: Path
    ) -> dict[str, Any]:
        work_dir = Path(work_dir)
        work_dir.mkdir(parents=True, exist_ok=True)
        audio_path = work_dir / f"{FINAL_AUDIO_NAME}.wav"
        # 已合成过则复用，避免 resume 重复合成 + task_id 漂移
        if not audio_path.is_file() or audio_path.stat().st_size < _MIN_AUDIO_BYTES:
            self._synth_sync(audio_path)
        task_path = work_dir / TASK_FILE
        task = _load_task(task_path) if task_path.is_file() else None
        if task is None or task.get("status") != "completed":
            task = {
                "task_id": uuid.uuid4().hex,
                "model": self.model,
                "status": "completed",
                "audio_url": "mock://local",
                "audio_path": str(audio_path),
                "duration": int(duration),
            }
            _save_task(task_path, task)
        return dict(task)


@lru_cache
def get_provider() -> MusicProvider | MockMusicProvider:
    """工厂：mock 模式或缺 token 时返回 Mock，否则返回真实客户端。"""
    cfg = get_graph_settings()
    if cfg.MUSIC_STUDIO_MOCK or not cfg.MUSIC_API_TOKEN:
        return MockMusicProvider()
    return MusicProvider(cfg)
