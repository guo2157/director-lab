"""音色口播唱歌整合 Phase 4：数字人唱歌（sing → task_type="sing"）Adapter。

职责：把「唱歌意图 + 收集到的参数」翻译成 `create_task_from_paths(task_type="sing")`。
- 音频来源：上传附件 或 音乐历史 `music_task_id`（**不能用 TTS/generated_audio_id**，唱歌是既有音轨）；
- 参考图：1–2 张（复用 mv 参考图落盘 + 角色 manifest 校验）；
- 风格 / 情绪 / 动作幅度：singing_style / singing_mood / motion_level。

铁律（技能域语料）：
- `sing` 不得映射为 mv/digital；
- 不得宣称「改歌曲原唱人声」——参考音频只影响演唱表达，不改原唱；
- 全程 MiniMax H3。

复用原则同 talking_adapter：运行期导入 service/media，不复制切片/落库，commit=False 交调用方。
"""
from __future__ import annotations

from pathlib import Path

from sqlalchemy.orm import Session

from app.services.chat.talking_adapter import AdapterError


def validate_singing_options(style: str, mood: str, motion: str) -> None:
    from app.mv import singing

    if style not in singing._STYLE_PROMPTS:
        raise AdapterError("singing_style_invalid", f"不支持的演唱风格：{style}")
    if mood not in singing._MOOD_PROMPTS:
        raise AdapterError("singing_mood_invalid", f"不支持的情绪：{mood}")
    if motion not in singing._MOTION_PROMPTS:
        raise AdapterError("singing_motion_invalid", f"不支持的动作幅度：{motion}")


def resolve_music_audio_path(db: Session, music_task_id: str) -> tuple[Path, str]:
    """音乐历史 → (真实音频路径, 标题)；任务不存在/未完成时抛 AdapterError。"""
    from app.core.config import stored_path
    from app.music import service as music_service

    task = music_service.get_task(db, music_task_id)
    if task is None:
        raise AdapterError("music_task_not_found", "音乐任务不存在")
    if task.status != "succeeded" or not task.audio_path:
        raise AdapterError("music_audio_not_ready", "所选音乐尚未生成完成")
    path = Path(str(stored_path(task.audio_path)))
    if not path.is_file():
        raise AdapterError("music_audio_missing", "所选音乐的音频文件已不存在")
    return path, (task.title or "历史歌曲")


def submit_singing_task(
    db: Session,
    *,
    audio_path: Path,
    audio_source: str,
    lyrics: str | None,
    reference_tmp_paths: list[tuple[Path, str]],
    singing_style: str,
    singing_mood: str,
    motion_level: str,
    aspect_ratio: str = "16:9",
    keep_bgm: bool = False,
    music_task_id: str | None = None,
    music_title: str | None = None,
    reference_roles: list[str] | None = None,
):
    """创建 task_type=sing 任务（复用 create_task_from_paths，commit=False）。"""
    from app.mv import service as mv_service

    try:
        task = mv_service.create_task_from_paths(
            db,
            audio_tmp_path=Path(audio_path),
            audio_source=audio_source,
            theme="唱歌视频",  # sing 会由 service 用 singing_theme 覆盖
            lyrics=lyrics,
            reference_tmp_paths=reference_tmp_paths,
            music_task_id=music_task_id,
            music_title=music_title,
            overwrite_oldest=False,
            task_type="sing",
            aspect_ratio=aspect_ratio,
            review_mode=None,  # sing 恒 auto
            singing_style=singing_style,
            singing_mood=singing_mood,
            motion_level=motion_level,
            reference_roles=reference_roles,
            commit=False,
        )
    except AdapterError:
        raise
    except Exception as exc:
        detail = getattr(exc, "detail", None)
        if isinstance(detail, dict):
            raise AdapterError(str(detail.get("code") or "singing_submit_failed"),
                               str(detail.get("message") or "唱歌视频提交失败")) from exc
        raise AdapterError("singing_submit_failed", f"唱歌视频提交失败：{exc}") from exc
    return task


__all__ = [
    "resolve_music_audio_path",
    "submit_singing_task",
    "validate_singing_options",
]
