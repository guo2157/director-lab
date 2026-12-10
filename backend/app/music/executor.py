"""音乐任务执行器：在 worker 线程池中调用 ComfyUI 生成单曲。

P0 纪律：网络提交、等待、下载、ffprobe、ffmpeg 全部在数据库事务之外执行，
仅用短事务读写任务状态。
"""
from __future__ import annotations

import json
import subprocess
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

from app.core.config import get_settings
from app.core.database import SessionLocal
from app.integrations import comfyui_pool
from app.integrations.comfyui import ComfyUIClient, ComfyUIError
from app.models.music import MusicTask
from app.music import workflow as music_workflow


def _now_naive() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _update(task_id: str, **fields) -> None:
    db = SessionLocal()
    try:
        task = db.get(MusicTask, task_id)
        if task is None:
            return
        for key, value in fields.items():
            setattr(task, key, value)
        db.commit()
        _bridge_sync(db, task_id)
    finally:
        db.close()


def _fail(task_id: str, code: str, message: str) -> None:
    db = SessionLocal()
    try:
        task = db.get(MusicTask, task_id)
        if task is None or task.error_code == "cancelled":
            return
        task.status = "failed"
        task.error_code = code
        task.error_message = (message or "")[:1000]
        task.finished_at = _now_naive()
        db.commit()
        _bridge_sync(db, task_id)
    finally:
        db.close()


def _bridge_sync(db, task_id: str) -> None:
    '''媒体任务桥（MC3 计划 §5.3）：状态落库后推进统一 Task 阶段。

    页面发起的音乐任务没有挂 TaskStage，桥接内部直接返回 0，不受影响；
    任何异常只记日志，不能反过来影响音乐任务本身。
    '''
    from app.services import media_task_bridge

    try:
        media_task_bridge.on_music_status(db, task_id)
    except Exception:  # noqa: BLE001 桥接失败不得中断音乐生成
        pass


def _probe_duration_ms(path: Path) -> int | None:
    try:
        proc = subprocess.run(
            ["ffprobe", "-v", "error", "-print_format", "json", "-show_format", str(path)],
            capture_output=True,
            text=True,
            timeout=30,
        )
        if proc.returncode != 0:
            return None
        duration = float((json.loads(proc.stdout or "{}").get("format") or {}).get("duration") or 0)
        return int(round(duration * 1000)) if duration > 0 else None
    except Exception:  # noqa: BLE001  探测失败不阻断任务
        return None


def _make_waveform(audio_path: Path, out_path: Path) -> bool:
    """用 ffmpeg showwavespic 生成波形缩略图 PNG；失败返回 False，不阻断任务。"""
    try:
        proc = subprocess.run(
            [
                "ffmpeg", "-y", "-v", "error", "-i", str(audio_path),
                "-filter_complex", "showwavespic=s=480x120:colors=0x4F8CFF",
                "-frames:v", "1", str(out_path),
            ],
            capture_output=True,
            text=True,
            timeout=60,
        )
        return proc.returncode == 0 and out_path.exists() and out_path.stat().st_size > 0
    except Exception:  # noqa: BLE001
        return False


def _execute_mock(task_id: str, snapshot: dict) -> dict:
    """render_mock 支路：跳过 ComfyUI，直接产出占位音频（D-11）。

    与 MV executor 的两处 mock 分支同源（app/services/mock_render.py），
    区别只在时长：音乐任务有明确的 duration_seconds，占位音频按它生成，
    这样歌曲卡上的时长、波形与真实产物一致，演示时不会被当成 1 秒残次品。
    状态流转、落盘路径、ffprobe 探时长、波形生成与任务桥全部复用真实链路，
    前端与产物消息零改动。
    """
    settings = get_settings()
    duration = snapshot.get("duration_seconds") or settings.music_default_duration_seconds
    try:
        duration = float(duration)
    except (TypeError, ValueError):
        duration = float(settings.music_default_duration_seconds)
    duration = min(max(duration, 1.0), float(settings.music_max_duration_seconds))
    media_dir = Path(settings.media_dir)
    target_dir = media_dir / "music"
    target_dir.mkdir(parents=True, exist_ok=True)
    audio_path = target_dir / f"{task_id}.wav"
    try:
        proc = subprocess.run(
            [
                "ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
                "-f", "lavfi",
                "-i", f"sine=frequency=440:duration={duration:.3f}",
                "-ar", "16000", "-ac", "1", "-c:a", "pcm_s16le",
                str(audio_path),
            ],
            capture_output=True,
            timeout=120,
        )
    except Exception as exc:  # noqa: BLE001  ffmpeg 缺失/超时按失败处理，与真实模式一致
        _fail(task_id, "mock_render_failed", f"生成占位音频失败：{exc}")
        return {"ok": False, "reason": "mock_render_failed"}
    if proc.returncode != 0 or not audio_path.exists():
        _fail(
            task_id,
            "mock_render_failed",
            "生成占位音频失败：" + proc.stderr.decode(errors="replace")[:300],
        )
        return {"ok": False, "reason": "mock_render_failed"}
    # 期间被用户取消：保持取消语义，不把取消覆盖成成功
    if not _is_running(task_id):
        return {"ok": False, "reason": "cancelled"}
    duration_ms = _probe_duration_ms(audio_path)
    waveform_path = target_dir / f"{task_id}_wave.png"
    has_waveform = _make_waveform(audio_path, waveform_path)
    _update(
        task_id,
        status="succeeded",
        progress=1.0,
        audio_path=audio_path.as_posix(),
        waveform_path=waveform_path.as_posix() if has_waveform else None,
        duration_ms=duration_ms,
        finished_at=_now_naive(),
        error_code=None,
        error_message=None,
    )
    return {"ok": True, "task_id": task_id, "duration_ms": duration_ms, "mock": True}


def execute_task(task_id: str) -> dict:
    settings = get_settings()

    # 1. 读取快照（短事务，随后关闭）
    db = SessionLocal()
    try:
        task = db.get(MusicTask, task_id)
        if task is None or task.status != "running":
            return {"ok": False, "reason": "not_running"}
        snapshot = {
            "lyrics": task.lyrics,
            "caption": task.caption,
            "duration_seconds": task.duration_seconds,
            "seed": task.seed,
            "tiled_decode": task.tiled_decode,
        }
    finally:
        db.close()

    # 1.5 Mock 渲染（D-11 / MC7）：无 ComfyUI 的环境也能把「写歌 → 出片」跑通。
    # 拦截点与 MV executor 保持一致，放在取客户端之前；提交、轮询、下载、
    # 探时长、波形、产物消息与任务桥全部复用真实链路。
    if settings.render_mock:
        return _execute_mock(task_id, snapshot)

    # 2. 实例池取客户端（自动探测与故障转移）
    try:
        client, instance = comfyui_pool.acquire_client_by_load()
    except ComfyUIError as exc:
        _fail(task_id, exc.code, exc.message)
        return {"ok": False, "reason": exc.code}

    # 3. 提交（事务外）
    wf = music_workflow.build_workflow(
        settings,
        caption=snapshot["caption"],
        lyrics=snapshot["lyrics"],
        duration_seconds=snapshot["duration_seconds"],
        seed=snapshot["seed"],
        tiled_decode=snapshot["tiled_decode"],
        filename_prefix=f"music/{task_id}",
    )
    try:
        prompt_id = client.submit_prompt(wf, client_id="director-lab-music")
    except ComfyUIError as exc:
        _fail(task_id, exc.code, exc.message)
        return {"ok": False, "reason": exc.code}
    _update(
        task_id,
        prompt_id=prompt_id,
        instance_url=(instance or {}).get("base_url"),
        progress=0.02,
    )
    return _wait_and_finish(task_id, client, prompt_id)


def start_resume(task_id: str, instance_url: str, prompt_id: str) -> None:
    """后台线程继续等待已有的远端任务（不重新提交）。"""
    client = ComfyUIClient(instance_url)
    threading.Thread(
        target=_wait_and_finish,
        args=(task_id, client, prompt_id),
        daemon=True,
        name=f"music-resume-{task_id}",
    ).start()


def _is_running(task_id: str) -> bool:
    db = SessionLocal()
    try:
        task = db.get(MusicTask, task_id)
        return task is not None and task.status == "running"
    finally:
        db.close()


def _wait_and_finish(task_id: str, client: ComfyUIClient, prompt_id: str) -> dict:
    settings = get_settings()
    # 等待完成（WebSocket 进度 + HTTP 终态兜底），进度回写节流
    last_progress_write = 0.0

    def _on_progress(progress: dict) -> None:
        nonlocal last_progress_write
        now = time.time()
        if now - last_progress_write < 1.5:
            return
        last_progress_write = now
        value = progress.get("value")
        maximum = progress.get("max")
        pct = 0.05
        try:
            if value is not None and maximum:
                pct = min(max(float(value) / float(maximum), 0.0), 1.0) * 0.9
            elif value is not None:
                pct = min(max(float(value), 0.0), 1.0) * 0.9
        except (TypeError, ValueError, ZeroDivisionError):
            pct = 0.05
        _update(task_id, progress=round(pct, 3))

    deadline = time.time() + float(settings.music_timeout_seconds)
    history = None
    done = False
    err = None
    connection_failures = 0
    while time.time() < deadline:
        window_end = min(deadline, time.time() + 60.0)
        # WebSocket 优先：/queue 不返回采样 step/total，只有 /ws 的 progress 事件能拿到实时进度；
        # 隧道不支持 WS 或断连时，wait_for_job_ws 会快速降级，下方再用 HTTP 轮询确认终态。
        try:
            done, err = client.wait_for_job_ws(
                prompt_id,
                client_id="director-lab-music",
                on_progress=_on_progress,
                poll_deadline=window_end,
            )
        except ComfyUIError:
            done, err = False, None
        if done:
            break
        try:
            history = client.get_history(prompt_id)
            connection_failures = 0
        except ComfyUIError as exc:
            connection_failures += 1
            if connection_failures >= 5:
                _fail(task_id, "comfy_unreachable", f"实例连接中断：{exc.message}")
                return {"ok": False, "reason": "comfy_unreachable"}
            time.sleep(min(5 * (2 ** (connection_failures - 1)), 30))
            continue
        if history is not None:
            done, err = client.is_job_done(history)
            if done:
                break
        time.sleep(float(settings.comfyui_poll_interval_seconds))

    # 5. 兜底确认终态
    if history is None:
        for _ in range(3):
            try:
                history = client.get_history(prompt_id)
            except ComfyUIError:
                history = None
            if history is not None:
                break
            time.sleep(1.0)
    if history is None:
        # 保留远端任务，便于在历史记录里「继续等待」或手动取消
        _fail(task_id, "comfy_timeout", f"等待超时（{int(settings.music_timeout_seconds)}s），可继续等待或取消远端任务")
        return {"ok": False, "reason": "comfy_timeout"}
    done, err = client.is_job_done(history)
    if not done:
        _fail(task_id, "comfy_timeout", "等待超时未完成")
        return {"ok": False, "reason": "comfy_timeout"}
    if err:
        code, _, message = str(err).partition(":")
        _fail(task_id, code or "comfy_execution_error", message or str(err))
        return {"ok": False, "reason": code}

    # 6. 下载产物（事务外）；若期间被用户取消，直接放弃
    if not _is_running(task_id):
        return {"ok": False, "reason": "cancelled"}
    try:
        outputs = client.extract_outputs(history)
        items = outputs.get(music_workflow.output_node_id(), [])
        audio_items = [item for item in items if item.get("kind") == "audio"] or items
        if not audio_items:
            _fail(task_id, "output_missing", "任务已完成但未产出音频文件")
            return {"ok": False, "reason": "output_missing"}
        item = audio_items[0]
        content = client.download_file(
            item["filename"], item.get("subfolder", ""), item.get("type", "output")
        )
    except ComfyUIError as exc:
        _fail(task_id, exc.code, exc.message)
        return {"ok": False, "reason": exc.code}

    media_dir = Path(settings.media_dir)
    target_dir = media_dir / "music"
    target_dir.mkdir(parents=True, exist_ok=True)
    ext = Path(item["filename"]).suffix or ".mp3"
    audio_path = target_dir / f"{task_id}{ext}"
    audio_path.write_bytes(content)

    duration_ms = _probe_duration_ms(audio_path)
    waveform_path = target_dir / f"{task_id}_wave.png"
    has_waveform = _make_waveform(audio_path, waveform_path)

    _update(
        task_id,
        status="succeeded",
        progress=1.0,
        audio_path=audio_path.as_posix(),
        waveform_path=waveform_path.as_posix() if has_waveform else None,
        duration_ms=duration_ms,
        finished_at=_now_naive(),
        error_code=None,
        error_message=None,
    )
    return {"ok": True, "task_id": task_id, "duration_ms": duration_ms}
