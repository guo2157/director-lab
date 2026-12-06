"""音乐小工具业务服务：任务创建、历史管理、队列认领、LLM 辅助。

事务纪律：本文件只做短事务；网络/生成/下载在 executor 中于事务外执行。
"""
from __future__ import annotations

import hashlib
import random
from datetime import datetime, timezone
from pathlib import Path

from sqlalchemy import func, select, update
from sqlalchemy.orm import Session

from app.core.config import get_settings, stored_path
from app.core.machine import get_machine_id
from app.integrations.llm import LLMClient, LLMError
from app.music import catalog
from app.models import ids
from app.models.music import MusicTask
from app.services.errors import biz_error

STATUS_LABELS = {
    "queued": "排队中",
    "running": "生成中",
    "succeeded": "已完成",
    "failed": "失败",
}

_SENSITIVE_FILE = Path(__file__).parent / "data" / "sensitive_words.txt"


def _now_naive() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _iso(value: datetime | None) -> str | None:
    if value is None:
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.isoformat().replace("+00:00", "Z")


def status_label(status: str) -> str:
    return STATUS_LABELS.get(status, status)


def serialize_task(task: MusicTask) -> dict:
    return {
        "id": task.id,
        "session_id": task.session_id,
        "title": task.title,
        "lyrics": task.lyrics,
        "caption": task.caption,
        "style": task.style,
        "mood": task.mood,
        "vocal_gender": task.vocal_gender,
        "free_text": task.free_text,
        "duration_seconds": task.duration_seconds,
        "seed": task.seed,
        "tiled_decode": task.tiled_decode,
        "status": task.status,
        "status_label": status_label(task.status),
        "progress": task.progress,
        "error_code": task.error_code,
        "error_message": task.error_message,
        "audio_url": f"/api/music/tasks/{task.id}/audio" if task.audio_path else None,
        "waveform_url": f"/api/music/tasks/{task.id}/waveform" if task.waveform_path else None,
        "duration_ms": task.duration_ms,
        "created_at": _iso(task.created_at),
        "started_at": _iso(task.started_at),
        "finished_at": _iso(task.finished_at),
        "has_audio": bool(task.audio_path),
        "is_retryable": task.status in ("failed", "succeeded"),
        # 超时/中断后远端任务可能还在跑：可继续等待或手动取消
        "can_resume_remote": (
            task.status == "failed"
            and task.error_code in ("comfy_timeout", "interrupted")
            and bool(task.prompt_id)
            and bool(task.instance_url)
        ),
        "can_cancel_remote": (
            task.status == "failed"
            and task.error_code != "cancelled"
            and bool(task.prompt_id)
            and bool(task.instance_url)
        ),
    }


def _load_sensitive_words() -> list[str]:
    try:
        lines = _SENSITIVE_FILE.read_text(encoding="utf-8").splitlines()
    except OSError:
        return []
    words = []
    for line in lines:
        word = line.strip()
        if word and not word.startswith("#"):
            words.append(word)
    return words


def check_sensitive(*texts: str) -> str | None:
    """本地子串匹配；命中返回命中的词（仅用于内部日志/提示，不回显完整上下文）。"""
    blob = "\n".join(t for t in texts if t).lower()
    if not blob:
        return None
    for word in _load_sensitive_words():
        if word.lower() in blob:
            return word
    return None


def build_fingerprint(*, lyrics: str, caption: str, duration_seconds: float, tiled_decode: bool) -> str:
    raw = "\x00".join([
        lyrics.strip(),
        caption.strip(),
        f"{float(duration_seconds):.2f}",
        "1" if tiled_decode else "0",
    ])
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _safe_media_path(stored: str | None) -> Path | None:
    """把落库路径解析为可删除/可读取的绝对路径，并限制在 media_dir 内。"""
    if not stored:
        return None
    media_root = get_settings().media_dir.resolve()
    path = Path(stored_path(stored)).resolve()
    try:
        path.relative_to(media_root)
    except ValueError:
        return None
    return path


def remove_task_files(task: MusicTask) -> None:
    for stored in (task.audio_path, task.waveform_path):
        path = _safe_media_path(stored)
        if path is None:
            continue
        try:
            path.unlink(missing_ok=True)
        except OSError:
            pass


def create_task(db: Session, payload: dict) -> MusicTask:
    settings = get_settings()
    if not settings.music_tool_enabled:
        raise biz_error(code="music_tool_disabled", http=403, message="音乐工具未启用")

    lyrics = str(payload.get("lyrics") or "").strip()
    if not lyrics:
        raise biz_error(code="empty_lyrics", http=422, message="歌词不能为空")
    if len(lyrics) > 8000:
        raise biz_error(code="lyrics_too_long", http=422, message="歌词过长（上限 8000 字符）")

    style = str(payload.get("style") or "").strip()[:64]
    mood = str(payload.get("mood") or "").strip()[:64]
    vocal_gender = str(payload.get("vocal_gender") or "").strip()[:32]
    title = str(payload.get("title") or "").strip()[:128]
    free_text = str(payload.get("free_text") or "").strip()
    if len(free_text) > 2000:
        raise biz_error(code="free_text_too_long", http=422, message="风格描述过长（上限 2000 字符）")

    language = str(payload.get("language") or "mandarin").strip().lower()[:32]
    if language not in catalog.LANGUAGE_VALUES:
        language = "mandarin"

    structure: list[dict] = []
    raw_structure = payload.get("structure")
    if isinstance(raw_structure, list):
        for item in raw_structure[:12]:
            if not isinstance(item, dict):
                continue
            name = str(item.get("name") or "").strip()[:24]
            emotion = str(item.get("emotion") or "").strip()[:32]
            try:
                seconds = float(item.get("seconds") or 0)
            except (TypeError, ValueError):
                continue
            if not name or seconds <= 0:
                continue
            structure.append({"name": name, "seconds": min(seconds, 600.0), "emotion": emotion})

    caption = str(payload.get("caption") or "").strip()
    if not caption:
        caption = catalog.build_caption(style, mood, vocal_gender, free_text, language, structure)
    if len(caption) > 4000:
        raise biz_error(code="caption_too_long", http=422, message="Caption 过长（上限 4000 字符）")

    hit = check_sensitive(lyrics, caption, free_text, title)
    if hit:
        raise biz_error(
            code="sensitive_content",
            http=422,
            message=f"内容包含敏感词（{hit}），请修改后重试",
        )

    try:
        duration = float(payload.get("duration_seconds") or settings.music_default_duration_seconds)
    except (TypeError, ValueError):
        raise biz_error(code="invalid_duration", http=422, message="时长必须是数字")
    if duration < 10:
        raise biz_error(code="invalid_duration", http=422, message="时长不能小于 10 秒")
    if duration > settings.music_max_duration_seconds:
        raise biz_error(
            code="invalid_duration",
            http=422,
            message=f"时长不能超过 {settings.music_max_duration_seconds} 秒",
        )

    tiled_decode = bool(payload.get("tiled_decode", False))
    seed_raw = payload.get("seed")
    seed = random.randint(0, 2**31 - 1) if seed_raw in (None, "") else int(seed_raw)

    session_id = str(payload.get("session_id") or "").strip()[:32] or ids.music_session_id()
    machine_id = get_machine_id()
    fingerprint = build_fingerprint(
        lyrics=lyrics, caption=caption, duration_seconds=duration, tiled_decode=tiled_decode
    )

    # 同内容再次提交：只换 seed 覆盖原记录（「重新生成」语义，不膨胀历史）
    existing = db.execute(
        select(MusicTask)
        .where(MusicTask.fingerprint == fingerprint, MusicTask.machine_id == machine_id)
        .order_by(MusicTask.created_at)
    ).scalars().first()
    if existing is not None:
        if existing.status == "running":
            raise biz_error(code="music_task_inflight", http=409, message="该歌曲正在生成中，请稍候")
        existing.seed = seed
        existing.session_id = session_id
        existing.machine_id = machine_id
        if title:
            existing.title = title
        existing.status = "queued"
        existing.progress = 0.0
        existing.error_code = None
        existing.error_message = None
        existing.prompt_id = None
        existing.instance_url = None
        existing.started_at = None
        existing.finished_at = None
        existing.duration_ms = None
        db.commit()
        return existing

    limit = max(1, int(settings.music_history_limit))
    count = int(
        db.scalar(
            select(func.count()).select_from(MusicTask).where(MusicTask.machine_id == machine_id)
        )
        or 0
    )
    if count >= limit:
        oldest = db.execute(
            select(MusicTask)
            .where(MusicTask.machine_id == machine_id)
            .order_by(MusicTask.created_at)
            .limit(1)
        ).scalars().first()
        if not bool(payload.get("overwrite_oldest")):
            raise biz_error(
                code="history_limit_reached",
                http=409,
                message=f"历史记录已达上限（{limit} 条），需确认覆盖最旧记录后才能继续",
                history_limit=limit,
                oldest_task_id=oldest.id if oldest else None,
                oldest_lyrics=(oldest.lyrics[:80] if oldest and oldest.lyrics else None),
            )
        if oldest is not None:
            if oldest.status == "running":
                raise biz_error(code="music_task_inflight", http=409, message="最旧记录仍在生成中，无法覆盖")
            remove_task_files(oldest)
            db.delete(oldest)
            db.flush()

    task = MusicTask(
        id=ids.music_task_id(),
        machine_id=machine_id,
        session_id=session_id,
        title=title,
        fingerprint=fingerprint,
        lyrics=lyrics,
        caption=caption,
        style=style,
        mood=mood,
        vocal_gender=vocal_gender,
        free_text=free_text,
        duration_seconds=duration,
        seed=seed,
        tiled_decode=tiled_decode,
        status="queued",
        progress=0.0,
    )
    db.add(task)
    db.commit()
    return task


def list_tasks(db: Session, *, limit: int | None = None, session_id: str | None = None) -> list[MusicTask]:
    """按机器 ID 返回历史列表；session_id 参数已废弃，仅为接口兼容保留。"""
    settings = get_settings()
    cap = max(1, int(settings.music_history_limit))
    size = min(int(limit or cap), cap)
    stmt = select(MusicTask).where(MusicTask.machine_id == get_machine_id())
    stmt = stmt.order_by(MusicTask.created_at.desc()).limit(size)
    return list(db.execute(stmt).scalars().all())


def ensure_machine_backfill(db: Session, *, batch_size: int = 500) -> int:
    """把 machine_id 为空的旧行回填为当前机器 ID（启动时调用；分批、幂等）。"""
    machine_id = get_machine_id()
    total = 0
    while True:
        row_ids = list(
            db.execute(
                select(MusicTask.id).where(MusicTask.machine_id.is_(None)).limit(batch_size)
            ).scalars()
        )
        if not row_ids:
            break
        db.execute(
            update(MusicTask)
            .where(MusicTask.id.in_(row_ids))
            .values(machine_id=machine_id)
        )
        db.commit()
        total += len(row_ids)
        if len(row_ids) < batch_size:
            break
    return total


def get_task(db: Session, task_id: str) -> MusicTask:
    task = db.get(MusicTask, task_id)
    if task is None:
        raise biz_error(code="music_task_not_found", http=404, message="音乐任务不存在")
    return task


def retry_task(db: Session, task_id: str, payload: dict | None = None) -> MusicTask:
    task = get_task(db, task_id)
    if task.status == "running":
        raise biz_error(code="music_task_inflight", http=409, message="任务正在生成中，请稍候")
    payload = payload or {}
    seed_raw = payload.get("seed")
    task.seed = random.randint(0, 2**31 - 1) if seed_raw in (None, "") else int(seed_raw)
    task.status = "queued"
    task.progress = 0.0
    task.error_code = None
    task.error_message = None
    task.prompt_id = None
    task.instance_url = None
    task.started_at = None
    task.finished_at = None
    task.duration_ms = None
    db.commit()
    return task


def mark_resuming(db: Session, task_id: str) -> MusicTask:
    """继续等待已有远端任务：只把状态切回 running，不重新提交工作流。"""
    task = get_task(db, task_id)
    if task.status == "running":
        raise biz_error(code="music_task_inflight", http=409, message="任务正在等待中，请稍候")
    task.status = "running"
    task.error_code = None
    task.error_message = None
    task.finished_at = None
    task.started_at = _now_naive()
    db.commit()
    return task


def mark_cancelled(db: Session, task_id: str) -> MusicTask:
    task = get_task(db, task_id)
    task.status = "failed"
    task.error_code = "cancelled"
    task.error_message = "已取消远端任务"
    task.finished_at = _now_naive()
    db.commit()
    return task


def delete_task(db: Session, task_id: str) -> None:
    task = get_task(db, task_id)
    if task.status == "running":
        raise biz_error(code="music_task_inflight", http=409, message="任务正在生成中，无法删除")
    remove_task_files(task)
    db.delete(task)
    db.commit()


def claim_next_task(db: Session) -> MusicTask | None:
    """worker 主循环在主业务队列为空时调用；单消费者，无需抢占式锁。"""
    task = db.execute(
        select(MusicTask).where(MusicTask.status == "queued").order_by(MusicTask.created_at).limit(1)
    ).scalars().first()
    if task is None:
        return None
    task.status = "running"
    task.progress = 0.0
    task.started_at = _now_naive()
    db.commit()
    return task


def recover_interrupted(db: Session) -> int:
    """应用重启：running 一律置 failed（ComfyUI 侧任务无法安全续跑），queued 保留。"""
    rows = list(db.execute(select(MusicTask).where(MusicTask.status == "running")).scalars().all())
    if not rows:
        return 0
    now = _now_naive()
    for task in rows:
        task.status = "failed"
        task.error_code = "interrupted"
        task.error_message = "应用重启导致任务中断，请重试"
        task.finished_at = now
    db.commit()
    return len(rows)


def _llm_chat(system: str, user: str, *, max_tokens: int) -> str:
    try:
        text = LLMClient().chat(system, user, json_mode=False, max_tokens=max_tokens)
    except LLMError as exc:
        raise biz_error(code=exc.code, http=503, message=f"LLM 调用失败：{exc.message}")
    except Exception as exc:  # noqa: BLE001  LLM 未配置等构造期异常统一转为 503
        raise biz_error(code="llm_unavailable", http=503, message=f"LLM 不可用：{exc}")
    text = (text or "").strip()
    if not text:
        raise biz_error(code="llm_empty_output", http=502, message="LLM 返回为空，请稍后重试")
    return text


def expand_caption(payload: dict) -> str:
    """把用户的一句话风格描述扩写为编曲/情绪描述（返回可拼进 Arrangement 的文本）。"""
    free_text = str(payload.get("free_text") or "").strip()
    if not free_text:
        raise biz_error(code="empty_free_text", http=422, message="请先填写风格/编曲描述")
    style = str(payload.get("style") or "").strip()
    mood = str(payload.get("mood") or "").strip()
    system = (
        "你是歌曲制作人。把用户的一句话风格描述扩写为一段可直接用于音乐生成模型的编曲说明，"
        "使用英文，60-120 词，只描述编曲、乐器、节奏、情绪与制作质感，不要写歌词，不要输出标题或解释。"
    )
    user = f"风格: {style or '未指定'}\n情绪: {mood or '未指定'}\n描述: {free_text}"
    return _llm_chat(system, user, max_tokens=600)


def insert_lyrics_tags(payload: dict) -> str:
    """给歌词插入结构标签（如 [Verse] / [Chorus]），原文文字保持不变。"""
    lyrics = str(payload.get("lyrics") or "").strip()
    if not lyrics:
        raise biz_error(code="empty_lyrics", http=422, message="歌词不能为空")
    if len(lyrics) > 8000:
        raise biz_error(code="lyrics_too_long", http=422, message="歌词过长（上限 8000 字符）")
    system = (
        "你是歌词排版助手。给歌词插入结构标签，可用标签：[Intro] [Verse] [Pre-Chorus] [Chorus] "
        "[Bridge] [Outro]。硬性要求：不得增删或改写任何歌词文字，只插入标签；"
        "输出仅包含处理后的歌词文本，不要解释。"
    )
    return _llm_chat(system, lyrics, max_tokens=4000)
