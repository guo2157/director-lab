"""音色口播唱歌整合 Phase 3：数字人口播（talking → task_type="digital"）Adapter。

职责：把「口播意图 + 收集到的参数」翻译成真实业务调用，
- TTS 音频：复用 `app.mv.api._generate_digital_audio`（同步生成 WAV，返回 audio_id）；
- 参考素材：复用 `app.mv.service.create_task_from_paths`（含角色 manifest 校验、探测、切片、任务落库）；
- 数字人档案：复用 `app.mv.avatars`（列表 / 解析参考规格）。

刻意约束：
- 复用 service/API 真实现，**不复制**探测/切片/落库逻辑，也不自造平行任务表；
- **不**在 services 层 import app.api 顶层（避免循环依赖），一律运行期导入；
- Adapter 只转换参数与统一错误，不写助手消息、不提交事务（commit=False 交调用方）。
"""
from __future__ import annotations

from pathlib import Path

from sqlalchemy.orm import Session


class AdapterError(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


def list_avatar_profiles(db: Session) -> dict:
    """列出可用数字人档案（复用 mv/avatars 序列化）。"""
    from app.mv import avatars as mv_avatars

    rows = mv_avatars.list_avatars(db)
    return rows or {"items": []}


def resolve_avatar_reference_specs(avatar_profile_id: str, db: Session) -> list[tuple[str, Path]]:
    """数字人档案 → 参考图规格 [(role, path)]；档案不存在/无素材时抛 AdapterError。"""
    from app.models import DigitalAvatarProfile
    from app.mv import avatars as mv_avatars

    avatar = db.get(DigitalAvatarProfile, avatar_profile_id)
    if avatar is None or getattr(avatar, "archived", 0):
        raise AdapterError("avatar_not_found", "数字人档案不存在")
    specs = mv_avatars.resolve_reference_specs(avatar)
    if not specs:
        raise AdapterError("avatar_portrait_required", "该数字人档案缺少可用的人物素材")
    return specs


def synthesize_tts_audio(
    db: Session,
    *,
    text: str,
    voice_library_id: str | None = None,
    speaker: str | None = None,
    emotion: str = "neutral",
    speed: float = 1.0,
) -> dict:
    """同步生成口播 TTS 音频，返回真实 audio 结果（含 audio_id / duration_ms / audio_url）。

    复用 `/api/mv/digital/audio` 背后的 `_generate_digital_audio`（同一实现，不重复合成逻辑）。
    """
    from app.mv import api as mv_api

    payload = {
        "text": text,
        "voice_library_id": voice_library_id or "",
        "speaker": speaker or "",
        "emotion": emotion or "neutral",
        "speed": speed or 1.0,
    }
    try:
        result = mv_api._generate_digital_audio(payload, db, job_id="talking_adapter")
    except Exception as exc:
        detail = getattr(exc, "detail", None)
        if isinstance(detail, dict):
            raise AdapterError(str(detail.get("code") or "digital_tts_failed"),
                               str(detail.get("message") or "口播音频生成失败")) from exc
        raise AdapterError("digital_tts_failed", f"口播音频生成失败：{exc}") from exc
    return result


def validate_script(script: str | None) -> str:
    from app.mv import service as mv_service

    return mv_service.validate_script(script)


def submit_digital_task(
    db: Session,
    *,
    audio_path: Path,
    audio_source: str,
    script: str,
    reference_tmp_paths: list[tuple[str, Path]],
    aspect_ratio: str = "9:16",
    review_mode: str | None = "manual",
    expression_style: str = "natural",
    appearance_prompt: str = "",
):
    """创建 task_type=digital 任务（复用 create_task_from_paths，commit=False）。

    参考图角色 manifest 校验在 create_task 内部按 task_type=digital 完成；
    这里显式把 task_type=digital / review_mode / expression_style 传下去。
    """
    from app.mv import service as mv_service

    try:
        task = mv_service.create_task_from_paths(
            db,
            audio_tmp_path=Path(audio_path),
            audio_source=audio_source,
            theme="数字人口播",
            lyrics=script,
            reference_tmp_paths=reference_tmp_paths,
            overwrite_oldest=False,
            task_type="digital",
            aspect_ratio=aspect_ratio,
            review_mode=review_mode or "manual",
            expression_style=expression_style or "natural",
            appearance_prompt=appearance_prompt or "",
            commit=False,
        )
    except Exception as exc:
        detail = getattr(exc, "detail", None)
        if isinstance(detail, dict):
            raise AdapterError(str(detail.get("code") or "digital_submit_failed"),
                               str(detail.get("message") or "口播任务提交失败")) from exc
        raise AdapterError("digital_submit_failed", f"口播任务提交失败：{exc}") from exc
    return task


__all__ = [
    "AdapterError",
    "list_avatar_profiles",
    "resolve_avatar_reference_specs",
    "submit_digital_task",
    "synthesize_tts_audio",
    "validate_script",
]
