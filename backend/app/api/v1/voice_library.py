"""全局音色库：预设、声音设计与声音克隆。"""
from __future__ import annotations

import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated, Literal, TypeAlias

from fastapi import APIRouter, Depends, File, UploadFile
from pydantic import BaseModel, Field
from sqlalchemy import or_
from sqlalchemy.orm import Session

from app.core.config import get_settings, stored_path
from app.core.database import get_db
from app.models import Asset, Job, SeriesLibraryAsset, VoiceLibrary, VoiceProfile, ids
from app.mv.media import probe_audio
from app.services import tts_params, tts_workflow
from app.services.errors import biz_error

router = APIRouter(prefix="/api/voice-library", tags=["voice-library"])

DbSession: TypeAlias = Annotated[Session, Depends(get_db)]
FileParam: TypeAlias = Annotated[UploadFile, File()]

STANDARD_PREVIEW_TEXT = "你好，这是音色试听。"
MAX_UPLOAD_BYTES = 20 * 1024 * 1024
ALLOWED_EXTENSIONS = {".mp3", ".wav", ".flac", ".m4a"}
SOURCE_TYPES = ("preset", "design", "clone")


class VoiceSave(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    source_type: Literal["preset", "design", "clone"]
    voice_code: str | None = Field(default=None, max_length=64)
    speaker_id: str | None = Field(default=None, max_length=64)
    display_name: str = Field(default="", max_length=100)
    language: str = Field(default="中文", max_length=64)
    gender_presentation: str = Field(default="unknown", max_length=16)
    perceived_age: str = Field(default="unknown", max_length=16)
    pitch: str = Field(default="unknown", max_length=16)
    timbre: list[str] = Field(default_factory=list)
    personality_tags: list[str] = Field(default_factory=list)
    speaking_styles: list[str] = Field(default_factory=list)
    description: str = Field(default="", max_length=2000)
    enabled: bool = True
    design_prompt: str | None = Field(default=None, max_length=500)
    reference_text: str | None = Field(default=None, max_length=2000)
    upload_token: str | None = None
    seed: int | None = Field(default=None, ge=0, le=2**31 - 1)
    # 草稿试听任务 ID：保存时把已经合成好的草稿音频直接挂成音色的标准试听缓存，
    # 避免入库后再点一次试听又白跑一次 TTS。
    preview_job_id: str | None = Field(default=None, max_length=64)


class VoicePatch(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=100)
    display_name: str | None = Field(default=None, max_length=100)
    language: str | None = Field(default=None, max_length=64)
    gender_presentation: str | None = Field(default=None, max_length=16)
    perceived_age: str | None = Field(default=None, max_length=16)
    pitch: str | None = Field(default=None, max_length=16)
    timbre: list[str] | None = None
    personality_tags: list[str] | None = None
    speaking_styles: list[str] | None = None
    description: str | None = Field(default=None, max_length=2000)
    enabled: bool | None = None
    source_type: str | None = None
    design_prompt: str | None = None
    reference_text: str | None = None
    upload_token: str | None = None
    seed: int | None = None


class PreviewRequest(BaseModel):
    text: str | None = Field(default=None, min_length=1, max_length=500)
    instruct: str = Field(default="", max_length=2000)
    language: str | None = None
    seed: int | None = Field(default=None, ge=0, le=2**31 - 1)
    # 口播页试听：与生成音频同口径的情绪/语速选项，让试听听到的就是成片的语气。
    emotion: str | None = Field(default=None, max_length=32)
    speed: float | None = Field(default=None, ge=0.5, le=2.0)


class DraftPreviewRequest(PreviewRequest):
    source_type: Literal["preset", "design", "clone"]
    voice_code: str | None = None
    speaker_id: str | None = None
    design_prompt: str | None = Field(default=None, max_length=500)
    reference_text: str | None = Field(default=None, max_length=2000)
    upload_token: str | None = None


def _draft_root() -> Path:
    root = Path(get_settings().media_dir) / "voice_library" / "drafts"
    root.mkdir(parents=True, exist_ok=True)
    return root.resolve()


def _stored_path(path: Path) -> str:
    try:
        return str(path.relative_to(Path.cwd())).replace("\\", "/")
    except ValueError:
        return str(path)


def _draft_path(token: str) -> tuple[Path, int]:
    try:
        uuid.UUID(token)
    except ValueError as exc:
        raise biz_error(code="voice_upload_not_found", http=404, message="上传草稿不存在") from exc
    meta = _draft_root() / f"{token}.json"
    if not meta.is_file():
        raise biz_error(code="voice_upload_not_found", http=404, message="上传草稿不存在")
    import json
    data = json.loads(meta.read_text(encoding="utf-8"))
    path = (_draft_root() / str(data["filename"])).resolve()
    if path.parent != _draft_root() or not path.is_file():
        raise biz_error(code="voice_upload_not_found", http=404, message="上传草稿不存在")
    return path, int(data["duration_ms"])


def _voice_out(item: VoiceLibrary) -> dict:
    return {
        "id": item.id,
        "voice_code": item.voice_code,
        "speaker_id": item.speaker_id,
        "name": item.name,
        "display_name": item.display_name,
        "source_type": item.source_type,
        "language": item.language,
        "gender_presentation": item.gender_presentation,
        "perceived_age": item.perceived_age,
        "pitch": item.pitch,
        "timbre": item.timbre or [],
        "personality_tags": item.personality_tags or [],
        "speaking_styles": item.speaking_styles or [],
        "description": item.description,
        "enabled": item.enabled,
        "design_prompt": item.design_prompt,
        "reference_text": item.reference_text,
        "reference_duration_ms": item.reference_duration_ms,
        "seed": item.seed,
        "preview_asset_id": item.preview_asset_id,
        "preview_url": f"/api/assets/{item.preview_asset_id}/file" if item.preview_asset_id else None,
    }


def _source_values(source_type: str, payload: VoiceSave | DraftPreviewRequest) -> dict:
    if source_type == "preset":
        voice_code = (payload.voice_code or payload.speaker_id or "").strip()
        if not voice_code:
            raise biz_error(code="voice_code_required", http=422, message="预设音色必须提供 voice_code")
        return {"voice_code": voice_code, "speaker_id": payload.speaker_id or voice_code,
                "design_prompt": None, "reference_audio_path": None, "reference_text": None,
                "reference_duration_ms": None}
    if source_type == "design":
        prompt = (payload.design_prompt or "").strip()
        if not prompt:
            raise biz_error(code="design_prompt_required", http=422, message="设计音色必须提供 design_prompt")
        return {"voice_code": None, "speaker_id": None, "design_prompt": prompt,
                "reference_audio_path": None, "reference_text": None, "reference_duration_ms": None}
    if not payload.upload_token:
        raise biz_error(code="reference_audio_required", http=422, message="克隆音色必须先上传参考音频")
    path, duration_ms = _draft_path(payload.upload_token)
    # 参考文本必填：Qwen3VoiceClone 节点没有 ref_text 会直接报错，
    # 留空时若沿用工作流模板里的示例文本（「你好。」）则与参考音频不符，
    # 克隆会退化成打满 max_new_tokens 的循环长音（实测 7 字合成出 163.8s）。
    reference_text = (payload.reference_text or "").strip()
    if not reference_text:
        raise biz_error(code="voice_reference_text_required", http=422,
                        message="克隆音色必须填写参考文本：请写下参考音频里说的那句话")
    return {"voice_code": None, "speaker_id": None, "design_prompt": None,
            "reference_audio_path": _stored_path(path), "reference_text": reference_text,
            "reference_duration_ms": duration_ms}


def _tts_snapshot(source_type: str, values: dict, text: str, instruct: str, language: str | None,
                  seed: int | None, db: Session) -> dict:
    voice_code = values["voice_code"] or f"global_{source_type}_{uuid.uuid4().hex}"
    # 预设音色的 speaker 只能传工作流声明的模型别名（Vivian / Uncle_Fu …）；
    # voice_code 是库内编号（female_f），直传会被 ComfyUI 判为「value_not_in_list」。
    voice_id = (values.get("speaker_id") or voice_code) if source_type == "preset" else voice_code
    mode = {"preset": "custom_voice", "design": "voice_design", "clone": "voice_clone"}[source_type]
    voice = VoiceProfile(
        voice_id=voice_id, voice_name=voice_code, mode=mode,
        language=language or "Chinese", default_instruct=(instruct if source_type == "preset" else values.get("design_prompt") or ""),
        voice_reference_text=values.get("reference_text"), voice_seed=seed,
    )
    params = tts_params.build_preview_params(voice, text)
    if source_type == "clone":
        ref_path = Path(values["reference_audio_path"])
        if not ref_path.is_absolute():
            ref_path = Path.cwd() / ref_path
        if not ref_path.is_file():
            raise biz_error(code="voice_reference_missing", http=422, message="参考音频文件不存在")
        params["tts_voice_ref"] = values["reference_audio_path"]
        params["__media__"] = {"tts_voice_ref": str(ref_path)}
    workflow = tts_workflow.resolve_tts_workflow_for_voice(db, voice)
    if workflow is None:
        raise biz_error(code="no_matching_workflow", http=422, message="该音色来源没有可用的 TTS 工作流")
    return {
        "workflow_id": workflow.id, "tts_params": params, "standard_text": text,
        "global_voice_preview": True,
    }


def _create_preview_job(snapshot: dict) -> Job:
    return Job(
        id=ids.job_id(), project_id=None, shot_id=None, workflow_id=snapshot["workflow_id"],
        job_type="generate_audio", status="queued", params=snapshot["tts_params"],
        input_snapshot=snapshot, priority=50,
        created_at=datetime.now(UTC).replace(tzinfo=None),
    )


def _enqueue(job: Job, db: Session) -> None:
    db.add(job)
    db.commit()


@router.get("/capabilities")
def capabilities(db: DbSession) -> dict:
    models = {
        "preset": "Qwen/Qwen3-TTS-12Hz-1.7B-CustomVoice",
        "design": "Qwen/Qwen3-TTS-12Hz-1.7B-VoiceDesign",
        "clone": "Qwen/Qwen3-TTS-12Hz-1.7B-Base",
    }
    guides = {
        "preset": "请安装并配置 CustomVoice TTS 工作流及 Qwen3-TTS-12Hz-1.7B-CustomVoice 权重",
        "design": "请安装并配置 VoiceDesign TTS 工作流及 Qwen3-TTS-12Hz-1.7B-VoiceDesign 权重",
        "clone": "请安装并配置 VoiceClone TTS 工作流及 Qwen3-TTS-12Hz-1.7B-Base 权重",
    }
    resolvers = {
        "preset": tts_workflow.resolve_preset_workflow,
        "design": tts_workflow.resolve_design_workflow,
        "clone": tts_workflow.resolve_clone_workflow,
    }
    # 仅表示后端能否解析到对应工作流，不代表已探测远端模型权重。
    sources = {
        source: {"available": resolver(db) is not None, "model": models[source], "install_guide": guides[source]}
        for source, resolver in resolvers.items()
    }
    return {
        "source_types": list(SOURCE_TYPES),
        "standard_preview_text": STANDARD_PREVIEW_TEXT,
        "models": models,
        **sources,
        "design_prompt_max_chars": 500,
        "clone_upload": {"extensions": sorted(ALLOWED_EXTENSIONS), "max_bytes": MAX_UPLOAD_BYTES,
                         "min_seconds": 3, "max_seconds": 30, "reference_text_optional": False},
        "immutable_source_after_save": True,
    }


@router.get("")
def list_voices(db: DbSession, search: str | None = None, source: str | None = None, gender: str | None = None,
                language: str | None = None, style: str | None = None, enabled: bool | None = None) -> dict:
    if source is not None and source not in SOURCE_TYPES:
        raise biz_error(code="invalid_source_type", http=422, message="source 必须为 preset/design/clone")
    stmt = db.query(VoiceLibrary)
    if search:
        term = f"%{search.strip()}%"
        stmt = stmt.filter(or_(VoiceLibrary.name.like(term), VoiceLibrary.display_name.like(term),
                               VoiceLibrary.voice_code.like(term), VoiceLibrary.description.like(term)))
    if source:
        stmt = stmt.filter(VoiceLibrary.source_type == source)
    if gender:
        stmt = stmt.filter(VoiceLibrary.gender_presentation == gender)
    if language:
        # 语种查询按「规范码 + 库内中文写法」一起匹配：库历史数据里存在
        # 「中文」「中文（京腔）」「Chinese」三种写法，只等值匹配会漏条目。
        exact, prefixes = tts_params.language_storage_variants(language)
        conditions = [VoiceLibrary.language.in_(exact)] if exact else []
        conditions += [VoiceLibrary.language.like(f"{prefix}%") for prefix in prefixes]
        if conditions:
            stmt = stmt.filter(or_(*conditions))
        else:
            stmt = stmt.filter(VoiceLibrary.language == language)
    if enabled is not None:
        stmt = stmt.filter(VoiceLibrary.enabled == enabled)
    items = stmt.order_by(VoiceLibrary.created_at.desc()).all()
    if style:
        items = [item for item in items if style in (item.speaking_styles or [])]
    return {"items": [_voice_out(item) for item in items], "total": len(items)}


@router.post("/upload")
async def upload_reference(file: FileParam) -> dict:
    suffix = Path(file.filename or "").suffix.lower()
    if suffix not in ALLOWED_EXTENSIONS:
        raise biz_error(code="voice_reference_format", http=422, message="参考音频仅支持 mp3/wav/flac/m4a")
    token = uuid.uuid4().hex
    path = _draft_root() / f"{token}{suffix}"
    size = 0
    try:
        with path.open("wb") as target:
            while chunk := await file.read(1024 * 1024):
                size += len(chunk)
                if size > MAX_UPLOAD_BYTES:
                    raise biz_error(code="voice_reference_too_large", http=422, message="参考音频不能超过 20MB")
                target.write(chunk)
        info = probe_audio(path)
        if not 3000 <= info.duration_ms <= 30000:
            raise biz_error(code="voice_reference_duration", http=422, message="参考音频时长必须为 3-30 秒")
    except Exception:
        path.unlink(missing_ok=True)
        raise
    finally:
        await file.close()
    import json
    (_draft_root() / f"{token}.json").write_text(
        json.dumps({"filename": path.name, "duration_ms": info.duration_ms}), encoding="utf-8")
    return {"upload_token": token, "duration_ms": info.duration_ms, "filename": file.filename}


def _draft_preview_asset_id(db: Session, job_id: str | None, source_type: str, values: dict) -> str | None:
    """把已完成的草稿试听任务的结果资产挂成音色的标准试听缓存。

    草稿试听用的就是标准试听文本，同一句话没必要入库后再合成一次。
    校验来源与提示词 / 参考音频一致，避免把别的音色的草稿音频挂上来。
    """
    if not job_id or source_type == "preset":
        return None
    job = db.get(Job, job_id)
    if job is None or job.job_type != "generate_audio" or job.status not in ("succeeded", "done"):
        return None
    snapshot = job.input_snapshot or {}
    if not snapshot.get("global_voice_preview") or snapshot.get("standard_preview"):
        return None
    params = snapshot.get("tts_params") or {}
    if source_type == "design":
        if params.get("tts_design_prompt") != values.get("design_prompt"):
            return None
    elif params.get("tts_voice_ref") != values.get("reference_audio_path"):
        return None
    assets = (job.result or {}).get("assets") or []
    audio = next((item for item in assets if item.get("asset_type") == "audio"), None)
    asset_id = audio.get("asset_id") if audio else None
    if not asset_id or db.get(Asset, asset_id) is None:
        return None
    return asset_id


@router.post("")
def save_voice(payload: VoiceSave, db: DbSession) -> dict:
    values = _source_values(payload.source_type, payload)
    voice_id = ids.voice_library_id()
    if payload.source_type != "preset":
        values["voice_code"] = f"global_{payload.source_type}_{voice_id}"
        values["speaker_id"] = values["voice_code"]
    if db.query(VoiceLibrary).filter(VoiceLibrary.voice_code == values["voice_code"]).first():
        raise biz_error(code="voice_code_exists", http=409, message="voice_code 已存在")
    # 预设音色按 speaker_id 唯一：从「模型音色」下拉新建时 voice_code 用的是模型别名
    # （Sohee），与历史条目（voice_code=female_i / speaker_id=Sohee）不是同一键，
    # 只查 voice_code 会让同一个模型音色在库里出现两条。
    if payload.source_type == "preset":
        duplicated = (
            db.query(VoiceLibrary)
            .filter(VoiceLibrary.source_type == "preset",
                    VoiceLibrary.speaker_id == values["speaker_id"])
            .first()
        )
        if duplicated is not None:
            raise biz_error(code="voice_preset_exists", http=409,
                            message=f"该模型音色已在音色库中：{duplicated.name}")
    dumped = payload.model_dump(
        exclude={"source_type", "voice_code", "speaker_id", "design_prompt", "reference_text",
                 "upload_token", "reference_duration_ms", "preview_job_id"})
    # 入库语种归一：中文→Chinese、英文→English…；带口音修饰的（中文（京腔））保留原文
    dumped["language"] = tts_params.normalize_language_storage(dumped.get("language")) or "Chinese"
    item = VoiceLibrary(id=voice_id, **values, **dumped, source_type=payload.source_type)
    item.preview_asset_id = _draft_preview_asset_id(db, payload.preview_job_id, payload.source_type, values)
    db.add(item)
    db.commit()
    db.refresh(item)
    return _voice_out(item)


@router.patch("/{voice_id}")
def update_voice(voice_id: str, payload: VoicePatch, db: DbSession) -> dict:
    item = db.get(VoiceLibrary, voice_id)
    if not item:
        raise biz_error(code="voice_not_found", http=404, message="音色不存在")
    changes = payload.model_dump(exclude_unset=True)
    source_keys = {"source_type", "design_prompt", "reference_text", "upload_token", "seed"}
    if any(key in changes for key in source_keys):
        raise biz_error(code="voice_source_immutable", http=409, message="声音源不可修改，请新建音色")
    if "language" in changes:
        changes["language"] = tts_params.normalize_language_storage(changes["language"]) or item.language
    for key, value in changes.items():
        setattr(item, key, value)
    db.commit()
    db.refresh(item)
    return _voice_out(item)


@router.delete("/{voice_id}")
def delete_voice(voice_id: str, db: DbSession) -> dict:
    item = db.get(VoiceLibrary, voice_id)
    if not item:
        raise biz_error(code="voice_not_found", http=404, message="音色不存在")
    referenced = db.query(VoiceProfile).filter(VoiceProfile.voice_library_id == voice_id).first() is not None
    referenced = referenced or db.query(SeriesLibraryAsset).filter(SeriesLibraryAsset.voice_library_id == voice_id).first() is not None
    if referenced:
        item.enabled = False
        db.commit()
        return {"deleted": False, "disabled": True, "voice": _voice_out(item)}
    if item.reference_audio_path:
        path = Path(item.reference_audio_path)
        if not path.is_absolute():
            path = Path.cwd() / path
        meta = path.with_suffix(".json")
        path.unlink(missing_ok=True)
        meta.unlink(missing_ok=True)
    db.delete(item)
    db.commit()
    return {"deleted": True, "disabled": False}


@router.post("/draft-preview")
def draft_preview(payload: DraftPreviewRequest, db: DbSession) -> dict:
    values = _source_values(payload.source_type, payload)
    snapshot = _tts_snapshot(payload.source_type, values,
                             payload.text or tts_params.default_preview_text(payload.language),
                             payload.instruct, payload.language, payload.seed, db)
    snapshot["standard_preview"] = False
    job = _create_preview_job(snapshot)
    _enqueue(job, db)
    return {"job_id": job.id, "cached": False, "standard_preview": False}


@router.post("/{voice_id}/preview")
def preview_voice(voice_id: str, db: DbSession, payload: PreviewRequest | None = None) -> dict:
    item = db.get(VoiceLibrary, voice_id)
    if not item or not item.enabled:
        raise biz_error(code="voice_not_found", http=404, message="音色不存在或已停用")
    payload = payload or PreviewRequest()
    # 带情绪/语速选项试听（口播页）：与生成音频同口径组装 tts_emotion 指令，
    # 且不走标准试听缓存（缓存是建音色时按中性语气合成的，带了情绪就不能复用）。
    tuned = item.source_type == "preset" and (
        payload.emotion is not None or payload.speed not in (None, 1.0)
    )
    instruct = tts_params.digital_instruct(payload.emotion, payload.speed) if tuned else payload.instruct
    standard = payload.text is None and not tuned
    expected_text = tts_params.default_preview_text(item.language)
    if standard and item.preview_asset_id:
        asset = db.get(Asset, item.preview_asset_id)
        # 缓存资产记录/文件可能已随清理丢失：此时必须回退到重新合成，
        # 否则前端拿到 404 预览地址只会「点开一片静音」。
        cached_path = stored_path(asset.file_path) if (asset and asset.file_path) else None
        meta = item.metadata_json if isinstance(item.metadata_json, dict) else {}
        cached_text = meta.get("preview_text")
        # 试听句要与当前语种默认句一致：旧缓存无记录时，中文音色沿用，非中文音色视为未命中
        text_ok = cached_text == expected_text or (
            cached_text is None and expected_text == tts_params.PREVIEW_TEXTS["Chinese"]
        )
        if text_ok and cached_path is not None and cached_path.exists():
            return {"job_id": None, "cached": True, "standard_preview": True,
                    "asset_id": asset.id, "preview_url": f"/api/assets/{asset.id}/file"}
    values = {"voice_code": item.voice_code, "speaker_id": item.speaker_id,
              "design_prompt": item.design_prompt, "reference_audio_path": item.reference_audio_path,
              "reference_text": item.reference_text}
    effective_language = payload.language or item.language
    snapshot = _tts_snapshot(item.source_type, values,
                             payload.text or tts_params.default_preview_text(effective_language),
                             instruct, effective_language, payload.seed or item.seed, db)
    snapshot["standard_preview"] = standard
    snapshot["voice_library_id"] = item.id
    job = _create_preview_job(snapshot)
    _enqueue(job, db)
    return {"job_id": job.id, "cached": False, "standard_preview": standard}
