"""音色相关 Agent 工具实现（Phase A：音色克隆 / 自定义音色接入导演台）。

风险分级（计划 Q1）：音色是角色维度的公共资产配置，与角色/场景/道具生成一致，
对话指令即构成授权，requires_approval=False、自动放行；但仍沿用
「request 建审批记录 → run 执行」的两段式结构，便于审计与幂等。
"""
from __future__ import annotations

from datetime import datetime

from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import Asset, Character, Project, ids
from app.models.audio import VoiceProfile
from app.services import approvals, tts_params, tts_workflow
from app.services.agent_tool_impls import ToolError


def _now_naive() -> datetime:
    return datetime.now()


def _character_in_project(db: Session, project_id: str, character_id: str) -> Character:
    ch = db.get(Character, character_id)
    if ch is None or ch.project_id != project_id:
        raise ToolError("character_not_found", f"项目中不存在该角色: {character_id}")
    return ch


def _voice_brief(v: VoiceProfile) -> dict:
    return {
        "voice_profile_id": v.id,
        "character_id": v.character_id,
        "voice_provider": v.voice_provider,
        "voice_model": v.voice_model,
        "mode": tts_params.normalize_voice_mode(v.mode),
        "voice_id": v.voice_id,
        "voice_name": v.voice_name,
        "language": v.language,
        "voice_library_id": v.voice_library_id,
        "voice_reference_asset_id": v.voice_reference_asset_id,
        "enabled": bool(v.enabled),
        "approved": bool(v.approved),
        "is_default": bool(v.is_default),
        "source": v.source,
    }


def _upsert_voice_profile(
    db: Session,
    *,
    character: Character,
    fields: dict,
) -> VoiceProfile:
    """单条覆盖语义（与 /api/audio/characters/{id}/voices 一致）：保留原 id，清理多余记录。"""
    existing = db.execute(
        select(VoiceProfile)
        .where(VoiceProfile.character_id == character.id)
        .order_by(VoiceProfile.created_at)
    ).scalars().all()
    vp = existing[0] if existing else None
    now = _now_naive()
    if vp is None:
        vp = VoiceProfile(
            id=ids.voice_profile_id(),
            project_id=character.project_id,
            character_id=character.id,
            created_at=now,
            updated_at=now,
            **fields,
        )
        db.add(vp)
    else:
        for k, v in fields.items():
            setattr(vp, k, v)
        vp.updated_at = now
        for extra in existing[1:]:
            db.delete(extra)
    db.flush()
    # 保证该角色仅此一条默认
    rows = db.execute(
        select(VoiceProfile).where(
            VoiceProfile.character_id == character.id,
            VoiceProfile.is_default == True,  # noqa: E712
        )
    ).scalars().all()
    for row in rows:
        row.is_default = False
    vp.is_default = True
    db.flush()
    return vp


def _resolve_speaker(
    db: Session, *, speaker_id: str | None, speaker_index: int | None, speaker_name: str | None
) -> dict:
    wf = tts_workflow.resolve_preset_workflow(db)
    entries = tts_workflow.speaker_entries(db, wf)
    if not entries:
        raise ToolError("voice_speaker_unavailable", "当前没有可用的系统音色（未导入预设 TTS 工作流）")
    if speaker_id:
        for item in entries:
            if str(item.get("speaker")) == speaker_id:
                return item
        raise ToolError("voice_speaker_not_found", f"系统音色中不存在: {speaker_id}")
    if speaker_index is not None:
        idx = int(speaker_index)
        if 1 <= idx <= len(entries):
            return entries[idx - 1]
        raise ToolError(
            "voice_speaker_index_out_of_range",
            f"系统音色只有 {len(entries)} 个，序号 {idx} 超出范围",
        )
    if speaker_name:
        needle = speaker_name.strip().lower()
        for item in entries:
            fields = [
                str(item.get("speaker") or ""),
                str(item.get("display_name") or ""),
                str(item.get("name") or ""),
            ]
            if any(needle in f.lower() or f.lower() in needle for f in fields if f):
                return item
        raise ToolError("voice_speaker_not_found", f"系统音色中找不到匹配: {speaker_name}")
    raise ToolError("tool_invalid_args", "需要指定 speaker_id / speaker_index（第 N 个）/ speaker_name 之一")


def _resolve_reference_mode(*, mode: str) -> str:
    normalized = tts_params.normalize_voice_mode(mode)
    if normalized not in (tts_params.VOICE_MODE_CLONE, tts_params.VOICE_MODE_PRESET):
        raise ToolError("tool_invalid_args", f"不支持的音色模式: {mode}")
    return normalized


class ListVoiceProfilesInput(BaseModel):
    project_id: str = Field(min_length=1, description="项目 ID（prj_ 前缀）")
    character_id: str | None = Field(default=None, description="可选：角色 ID（chr_ 前缀）")
    character_name: str | None = Field(default=None, description="可选：角色名（模糊匹配）")


class ListAvailableSpeakersInput(BaseModel):
    project_id: str | None = Field(default=None, description="可选：项目 ID，用于过滤被禁用的系统音色")
    query: str | None = Field(default=None, description="可选：按名称/描述关键词过滤")


class RequestVoiceCloneInput(BaseModel):
    session_id: str | None = Field(default=None, description="会话 ID（服务端注入）")
    project_id: str = Field(min_length=1, description="项目 ID（prj_ 前缀）")
    character_id: str = Field(min_length=1, description="角色 ID（chr_ 前缀）")
    reference_asset_id: str = Field(min_length=1, description="参考音频资产 ID（ast_ 前缀，音频类）")
    voice_name: str | None = Field(default=None, description="可选：音色显示名")
    reference_text: str | None = Field(default=None, description="可选：参考音频对应的文本")
    language: str = Field(default="Chinese", description="语言，默认 Chinese")


class RunVoiceCloneInput(BaseModel):
    confirmation_id: str = Field(min_length=1, description="审批记录 ID（agc_ 前缀）")


class RequestCustomVoiceInput(BaseModel):
    session_id: str | None = Field(default=None, description="会话 ID（服务端注入）")
    project_id: str = Field(min_length=1, description="项目 ID（prj_ 前缀）")
    character_id: str = Field(min_length=1, description="角色 ID（chr_ 前缀）")
    speaker_id: str | None = Field(default=None, description="系统音色 speaker 标识")
    speaker_index: int | None = Field(default=None, ge=1, description="第 N 个系统音色（1 起）")
    speaker_name: str | None = Field(default=None, description="按名称匹配系统音色")
    voice_name: str | None = Field(default=None, description="可选：音色显示名")
    language: str | None = Field(default=None, description="可选：语言（缺省用系统音色语言）")


class RunCustomVoiceInput(BaseModel):
    confirmation_id: str = Field(min_length=1, description="审批记录 ID（agc_ 前缀）")


def _require_project(db: Session, project_id: str) -> Project:
    project = db.get(Project, project_id)
    if project is None:
        raise ToolError("project_not_found", f"项目不存在: {project_id}")
    return project


def tool_list_voice_profiles(
    db: Session,
    *,
    project_id: str,
    character_id: str | None = None,
    character_name: str | None = None,
) -> dict:
    _require_project(db, project_id)
    query = select(VoiceProfile).where(VoiceProfile.project_id == project_id)
    ch = None
    if character_id:
        ch = _character_in_project(db, project_id, character_id)
        query = query.where(VoiceProfile.character_id == character_id)
    elif character_name:
        needle = character_name.strip()
        candidates = db.execute(
            select(Character).where(Character.project_id == project_id)
        ).scalars().all()
        matched = [c for c in candidates if needle and needle in (c.name or "")]
        if not matched:
            raise ToolError("character_not_found", f"项目中找不到角色: {character_name}")
        if len(matched) > 1:
            raise ToolError(
                "character_ambiguous",
                f"匹配到多个角色: {', '.join(c.name for c in matched)}，请提供更准确的名字",
            )
        ch = matched[0]
        query = query.where(VoiceProfile.character_id == ch.id)
    rows = db.execute(query.order_by(VoiceProfile.created_at)).scalars().all()
    names = {}
    if rows:
        char_ids = {v.character_id for v in rows}
        for c in db.execute(select(Character).where(Character.id.in_(char_ids))).scalars():
            names[c.id] = c.name
    return {
        "project_id": project_id,
        "character_id": ch.id if ch else None,
        "character_name": ch.name if ch else None,
        "count": len(rows),
        "profiles": [{**_voice_brief(v), "character_name": names.get(v.character_id)} for v in rows],
    }


def tool_list_available_speakers(
    db: Session,
    *,
    project_id: str | None = None,
    query: str | None = None,
) -> dict:
    wf = tts_workflow.resolve_preset_workflow(db)
    disabled: set[str] = set()
    if project_id:
        project = _require_project(db, project_id)
        cfg = ((project.settings or {}).get("audio_config") or {})
        disabled = {str(x) for x in (cfg.get("disabled_speakers") or [])}
    needle = (query or "").strip().lower()
    speakers: list[dict] = []
    for idx, entry in enumerate(tts_workflow.speaker_entries(db, wf), start=1):
        if needle:
            hay = " ".join(
                str(entry.get(k) or "")
                for k in ("speaker", "display_name", "name", "description", "language")
            ).lower()
            if needle not in hay:
                continue
        speakers.append({
            **entry,
            "index": idx,
            "enabled": str(entry.get("speaker")) not in disabled,
            "preview_url": f"/api/audio/speakers/{entry.get('speaker')}/preview" if entry.get("speaker") else None,
        })
    return {
        "workflow_id": wf.id if wf else None,
        "count": len(speakers),
        "speakers": speakers,
    }


def tool_request_voice_clone(
    db: Session,
    *,
    session_id: str | None = None,
    project_id: str,
    character_id: str,
    reference_asset_id: str,
    voice_name: str | None = None,
    reference_text: str | None = None,
    language: str = "Chinese",
) -> dict:
    _require_project(db, project_id)
    ch = _character_in_project(db, project_id, character_id)
    ref = db.get(Asset, reference_asset_id)
    if ref is None or ref.project_id != project_id:
        raise ToolError("reference_asset_not_found", f"项目中没有该参考音频资产: {reference_asset_id}")
    asset_type = (getattr(ref, "asset_type", "") or "").lower()
    mime = (getattr(ref, "mime_type", "") or "").lower()
    if "audio" not in asset_type and not mime.startswith("audio/") and not (
        (ref.file_path or "").lower().endswith((".wav", ".mp3", ".flac", ".m4a", ".ogg"))
    ):
        raise ToolError(
            "reference_asset_not_audio", "参考资产不是音频文件，请上传音频作为声音克隆参考"
        )
    args = {
        "project_id": project_id,
        "character_id": character_id,
        "reference_asset_id": reference_asset_id,
        "voice_name": voice_name or f"{ch.name} 克隆音色",
        "reference_text": reference_text,
        "language": language or "Chinese",
    }
    confirmation = approvals.create_confirmation(
        db,
        session_id=session_id,
        tool_name="run_voice_clone",
        args=args,
        goal=f"为角色「{ch.name}」配置克隆音色（对话即授权，自动执行）",
        risk_level="low",
    )
    return {
        "confirmation_id": confirmation.id,
        "status": confirmation.status,
        "character_id": character_id,
        "character_name": ch.name,
        "reference_asset_id": reference_asset_id,
        "voice_name": args["voice_name"],
    }


def tool_run_voice_clone(db: Session, *, confirmation_id: str) -> dict:
    from app.models import AgentConfirmation

    confirmation = db.get(AgentConfirmation, confirmation_id)
    if confirmation is None:
        raise ToolError("confirmation_not_found", "审批记录不存在")
    if confirmation.status != "approved":
        raise ToolError(
            "approval_required", f"审批未通过（当前 {confirmation.status}），不能执行音色配置"
        )
    args = dict(confirmation.args or {})
    project_id = args.get("project_id")
    character_id = args.get("character_id")
    if not project_id or not character_id:
        raise ToolError("tool_invalid_args", "审批记录缺少必要参数")
    ch = _character_in_project(db, project_id, character_id)
    reference_asset_id = args.get("reference_asset_id")
    if not reference_asset_id:
        raise ToolError("voice_reference_required", "克隆音色缺少参考音频")
    ref = db.get(Asset, reference_asset_id)
    if ref is None or ref.project_id != project_id:
        raise ToolError("reference_asset_not_found", "参考音频资产不存在")
    vp = _upsert_voice_profile(
        db,
        character=ch,
        fields={
            "voice_provider": "qwen3_tts",
            "voice_model": "Qwen/Qwen3-TTS-12Hz-1.7B-Base",
            "mode": _resolve_reference_mode(mode="clone"),
            "voice_id": f"clone-{character_id}",
            "voice_name": args.get("voice_name") or f"{ch.name} 克隆音色",
            "language": args.get("language") or "Chinese",
            "default_instruct": "",
            "speed": 1.0,
            "pitch": None,
            "default_emotion": "neutral",
            "voice_reference_asset_id": reference_asset_id,
            "voice_reference_text": args.get("reference_text"),
            "voice_seed": None,
            "enabled": True,
            "approved": True,
            "source": "agent_chat",
        },
    )
    db.commit()
    return {"voice_profile": _voice_brief(vp), "character_id": ch.id, "character_name": ch.name}


def tool_request_custom_voice(
    db: Session,
    *,
    session_id: str | None = None,
    project_id: str,
    character_id: str,
    speaker_id: str | None = None,
    speaker_index: int | None = None,
    speaker_name: str | None = None,
    voice_name: str | None = None,
    language: str | None = None,
) -> dict:
    _require_project(db, project_id)
    ch = _character_in_project(db, project_id, character_id)
    speaker = _resolve_speaker(
        db, speaker_id=speaker_id, speaker_index=speaker_index, speaker_name=speaker_name
    )
    args = {
        "project_id": project_id,
        "character_id": character_id,
        "speaker_id": speaker.get("speaker"),
        "voice_name": voice_name or speaker.get("display_name") or speaker.get("speaker"),
        "language": language or speaker.get("language") or "Chinese",
    }
    confirmation = approvals.create_confirmation(
        db,
        session_id=session_id,
        tool_name="run_custom_voice",
        args=args,
        goal=f"为角色「{ch.name}」绑定系统音色「{args['voice_name']}」（对话即授权，自动执行）",
        risk_level="low",
    )
    return {
        "confirmation_id": confirmation.id,
        "status": confirmation.status,
        "character_id": character_id,
        "character_name": ch.name,
        "speaker_id": args["speaker_id"],
        "voice_name": args["voice_name"],
    }


def tool_run_custom_voice(db: Session, *, confirmation_id: str) -> dict:
    from app.models import AgentConfirmation

    confirmation = db.get(AgentConfirmation, confirmation_id)
    if confirmation is None:
        raise ToolError("confirmation_not_found", "审批记录不存在")
    if confirmation.status != "approved":
        raise ToolError(
            "approval_required", f"审批未通过（当前 {confirmation.status}），不能执行音色配置"
        )
    args = dict(confirmation.args or {})
    project_id = args.get("project_id")
    character_id = args.get("character_id")
    if not project_id or not character_id:
        raise ToolError("tool_invalid_args", "审批记录缺少必要参数")
    ch = _character_in_project(db, project_id, character_id)
    speaker_id = args.get("speaker_id")
    if not speaker_id:
        raise ToolError("tool_invalid_args", "缺少系统音色 speaker 标识")
    vp = _upsert_voice_profile(
        db,
        character=ch,
        fields={
            "voice_provider": "qwen3_tts",
            "voice_model": "Qwen/Qwen3-TTS-12Hz-1.7B-CustomVoice",
            "mode": _resolve_reference_mode(mode="custom_voice"),
            "voice_id": speaker_id,
            "voice_name": args.get("voice_name") or speaker_id,
            "language": args.get("language") or "Chinese",
            "default_instruct": "",
            "speed": 1.0,
            "pitch": None,
            "default_emotion": "neutral",
            "voice_reference_asset_id": None,
            "voice_reference_text": None,
            "voice_seed": None,
            "enabled": True,
            "approved": True,
            "source": "agent_chat",
        },
    )
    db.commit()
    return {"voice_profile": _voice_brief(vp), "character_id": ch.id, "character_name": ch.name}


__all__ = [
    "ListAvailableSpeakersInput",
    "ListVoiceProfilesInput",
    "RequestCustomVoiceInput",
    "RequestVoiceCloneInput",
    "RunCustomVoiceInput",
    "RunVoiceCloneInput",
    "tool_list_available_speakers",
    "tool_list_voice_profiles",
    "tool_request_custom_voice",
    "tool_request_voice_clone",
    "tool_run_custom_voice",
    "tool_run_voice_clone",
]
