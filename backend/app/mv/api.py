"""MV（音乐转视频）HTTP API（前缀 /api/mv，main.py 注册）。

V1 边界：独立于主业务队列与资产库；不写 Job / Workflow / Asset。
创建任务（音频上传）在音频阶段接入，其余状态机操作在此提供。
"""
from __future__ import annotations

import logging
import mimetypes
import re
import shutil
import time
import uuid
from pathlib import Path
from typing import Annotated

from fastapi import APIRouter, BackgroundTasks, Depends, File, Form, HTTPException, UploadFile
from fastapi.responses import FileResponse
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.orm import Session

from app.core.config import get_settings, stored_path
from app.core.database import SessionLocal, get_db
from app.core.machine import get_machine_id
from app.integrations import comfyui_pool
from app.integrations.comfyui import ComfyUIClient, ComfyUIError
from app.models.audio import AudioSegment, VoiceLibrary, VoiceProfile
from app.models.digital import DigitalAvatarProfile
from app.models.mv import MvAsset
from app.music import service as music_service
from app.mv import audio_jobs, caption_timeline, service, singing
from app.mv import avatars as mv_avatars
from app.mv import descriptions as mv_descriptions
from app.mv import digital_plan as mv_digital_plan
from app.mv import digital_render_service as mv_digital_render
from app.mv import media as mv_media
from app.mv import progress as mv_progress
from app.mv import references as mv_refs
from app.mv import storyboard_store as mv_storyboard_store
from app.mv import workflow as mv_workflow
from app.services import tts_capabilities, tts_params, tts_workflow
from app.services.errors import biz_error
from app.services.workflow_inject import find_output_nodes, inject_params

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/mv", tags=["mv"])


@router.get("/meta")
def get_meta() -> dict:
    settings = get_settings()
    return {
        "enabled": settings.mv_tool_enabled,
        "history_limit": int(settings.mv_history_limit),
        "max_segments": int(settings.mv_max_segments),
        "segment_seconds": service.SEGMENT_SECONDS,
        "segment_frames": service.SEGMENT_FRAMES,
        "min_segment_frames": service.MIN_SEGMENT_FRAMES,
        "max_segment_frames": service.MAX_SEGMENT_FRAMES,
        "max_audio_seconds": float(settings.mv_audio_max_seconds),
        "max_audio_bytes": int(settings.mv_audio_max_bytes),
        "max_references": 3,
        "digital_max_segments": int(settings.mv_digital_max_segments),
        "digital_max_audio_seconds": float(min(
            settings.mv_digital_max_seconds,
            settings.mv_digital_max_segments * service.SEGMENT_SECONDS,
        )),
        "digital_max_audio_bytes": int(settings.mv_digital_max_bytes),
    }


_DIGITAL_AUDIO_ID = re.compile(r"^digital_tts_[0-9a-f]{32}$")


def _digital_audio_path(audio_id: str) -> Path:
    if not _DIGITAL_AUDIO_ID.fullmatch(audio_id):
        raise biz_error(code="digital_audio_not_found", http=404, message="生成音频不存在或已过期，请重新生成")
    path = (mv_media.uploads_dir() / f"{audio_id}.wav").resolve()
    if path.parent != mv_media.uploads_dir().resolve() or not path.is_file():
        raise biz_error(code="digital_audio_not_found", http=404, message="生成音频不存在或已过期，请重新生成")
    return path


@router.get("/digital/capabilities")
def get_digital_capabilities(db: Annotated[Session, Depends(get_db)]) -> dict:
    """数字人口播能力：TTS 参数支持度（由工作流标记解析）、视频/图像工作流与角色清单。"""
    settings = get_settings()
    return {
        "tts": tts_capabilities.voice_mode_capabilities(db),
        "video": {
            "h3_ref2va": {
                "available": bool(settings.mv_tool_enabled),
                "max_reference_images": len(mv_workflow.REFERENCE_SLOTS) + 1,
                "default_segment_seconds": service.SEGMENT_SECONDS,
            }
        },
        "image": {
            "qwen_image": {"available": bool(settings.mv_tool_enabled), "supports_multi_reference": True}
        },
        "reference_roles": list(mv_refs.ROLES),
    }


@router.get("/digital/voices")
def list_digital_voices(db: Annotated[Session, Depends(get_db)]) -> dict:
    workflow = tts_workflow.resolve_preset_workflow(db)
    return {
        "items": tts_workflow.speaker_entries(db, workflow),
        "workflow_id": workflow.id if workflow else None,
    }


def _synthesize_digital_audio(workflow, params: dict, job_id: str) -> tuple[bytes, str]:
    if get_settings().render_mock:
        from app.services.mock_render import mock_outputs

        records = mock_outputs(find_output_nodes(workflow.definition), "digital-tts")
        record = next((item for item in records if item.get("out_name") in {"audio", "output"}) , records[0])
        return record["content"], ".wav"

    client, _ = comfyui_pool.acquire_client_by_load()
    reference_path = params.pop("__reference_audio_path__", None)
    if reference_path:
        params["tts_voice_ref"] = client.upload_audio(
            str(reference_path), filename=Path(reference_path).name
        )
    injected, _ = inject_params(workflow.definition, params)
    client_id = f"director-lab:mv:digital-tts:{uuid.uuid4().hex}"
    prompt_id = client.submit_prompt(injected, client_id=client_id)
    mv_progress.update_digital_audio(job_id, prompt_id=prompt_id, stage="ComfyUI 正在生成音频")
    deadline = time.time() + get_settings().comfyui_job_timeout_seconds
    while time.time() < deadline:
        window_end = min(deadline, time.time() + 30)
        done, error = client.wait_for_job_ws(
            prompt_id,
            client_id=client_id,
            on_progress=lambda payload: mv_progress.record(prompt_id, payload),
            poll_deadline=window_end,
        )
        if done:
            break
    else:
        done, error = False, None
    if not done:
        raise ComfyUIError("comfy_timeout", "口播音频生成超时，请稍后重试")
    if error:
        raise ComfyUIError("comfy_execution_error", error)
    history = client.get_history(prompt_id)
    if history is None:
        raise ComfyUIError("output_missing", "口播音频产物缺失")
    outputs = client.extract_outputs(history)
    for node_id in find_output_nodes(workflow.definition).values():
        items = outputs.get(node_id) or []
        if items:
            item = items[0]
            content = client.download_file(
                item["filename"], item.get("subfolder", ""), item.get("type", "output")
            )
            suffix = Path(item["filename"]).suffix.lower()
            return content, suffix if suffix in mv_media.AUDIO_EXTS else ".wav"
    raise ComfyUIError("output_missing", "口播音频工作流没有输出文件")


def _generate_digital_audio(payload: dict, db: Session, job_id: str) -> dict:
    text = str((payload or {}).get("text") or "").strip()
    voice_library_id = str((payload or {}).get("voice_library_id") or "").strip()
    speaker = str((payload or {}).get("speaker") or "").strip()
    emotion = str((payload or {}).get("emotion") or "neutral").strip() or "neutral"
    try:
        speed = float((payload or {}).get("speed") or 1.0)
    except (TypeError, ValueError) as exc:
        raise biz_error(code="digital_tts_invalid", http=422, message="语速必须是数字") from exc
    if not text or len(text) > 5000:
        raise biz_error(code="digital_tts_invalid", http=422, message="口播文案不能为空，且不能超过 5000 字")
    if not 0.5 <= speed <= 2.0:
        raise biz_error(code="digital_tts_invalid", http=422, message="语速范围为 0.5–2.0 倍")
    if not voice_library_id and not speaker:
        raise biz_error(code="digital_voice_invalid", http=422, message="请选择音色")

    if voice_library_id:
        library = db.get(VoiceLibrary, voice_library_id)
        if library is None:
            raise biz_error(code="voice_library_not_found", http=404, message="全局音色不存在")
        if not library.enabled:
            raise biz_error(code="voice_library_disabled", http=409, message="全局音色已停用")
        voice = tts_params.resolve_library_voice(db, voice_library_id)
        speaker = voice.voice_id
    else:
        library = None
        voice = VoiceProfile(
            voice_id=speaker, voice_name=speaker, language="Chinese",
            mode=tts_params.VOICE_MODE_PRESET, default_instruct="",
        )
    workflow = tts_workflow.resolve_tts_workflow_for_voice(db, voice)
    if workflow is None:
        raise biz_error(code="no_matching_workflow", http=422, message="该音色来源没有可用的 TTS 工作流")
    if voice.mode == tts_params.VOICE_MODE_PRESET:
        voices = tts_workflow.speaker_entries(db, workflow)
        selected = next((item for item in voices if item["speaker"] == speaker), None)
        if selected is None:
            raise biz_error(code="digital_voice_invalid", http=422, message="请选择当前 TTS 工作流支持的音色")
        languages = selected.get("language") or []
        voice.language = languages[0] if languages else voice.language or "Chinese"
        voice.voice_name = selected.get("display_name") or voice.voice_name or speaker
        instruct = tts_params.digital_instruct(emotion, speed)
        segment = AudioSegment(text=text, emotion=emotion, speed=speed)
    else:
        instruct = None
        segment = AudioSegment(text=text)
    params = tts_params.build_params(segment, voice, instruct_override=instruct)
    # 工作流未声明的参数不会被 inject_params 写入，这里显式剔除并记录，避免 UI 声称生效
    params, ignored_params = tts_capabilities.filter_declared_params(workflow, params)
    caps = tts_capabilities.workflow_capabilities(workflow)
    requested_keys = {
        "tts_emotion": (("emotion" in (payload or {})) and emotion not in {"", "neutral"}),
        "tts_speed": bool((payload or {}).get("speed")) and speed != 1.0,
    }
    capability_by_key = {"tts_emotion": "supports_emotion", "tts_speed": "supports_speed"}
    for key, requested in requested_keys.items():
        if not requested or key in params or key in ignored_params:
            continue
        if not caps[capability_by_key[key]]:
            ignored_params.append(key)
    ignored_params = sorted(set(ignored_params))
    if library is not None and library.source_type == "clone":
        params.pop("tts_voice_ref", None)
        reference_path = stored_path(library.reference_audio_path)
        if not reference_path.is_absolute():
            reference_path = Path.cwd() / reference_path
        if not reference_path.is_file():
            raise biz_error(code="voice_reference_missing", http=422, message="克隆音色参考音频不存在，请重新创建音色")
        params["__reference_audio_path__"] = reference_path
    try:
        content, suffix = _synthesize_digital_audio(workflow, params, job_id)
    except ComfyUIError as exc:
        raise biz_error(code=exc.code, http=502, message=f"口播音频生成失败：{exc.message}") from exc
    if not content:
        raise biz_error(code="output_missing", http=502, message="口播音频产物为空，请重试")

    audio_id = f"digital_tts_{uuid.uuid4().hex}"
    # 统一保存为 WAV：产物若不是 WAV，先按原格式落盘后转码，保证试听与切片兼容。
    raw_path = mv_media.uploads_dir() / f"{audio_id}_raw{suffix}"
    audio_path = mv_media.uploads_dir() / f"{audio_id}.wav"
    try:
        raw_path.write_bytes(content)
        if suffix != ".wav":
            import subprocess

            proc = subprocess.run(
                ["ffmpeg", "-y", "-v", "error", "-i", str(raw_path), "-ac", "2", "-ar", "48000", str(audio_path)],
                capture_output=True, text=True, timeout=180, check=False,
            )
            if proc.returncode != 0:
                raise biz_error(code="digital_tts_failed", http=502, message="口播音频转码失败，请重试")
        else:
            raw_path.replace(audio_path)
        info = mv_media.probe_audio(audio_path)
    except Exception:
        audio_path.unlink(missing_ok=True)
        raise
    finally:
        raw_path.unlink(missing_ok=True)
    return {
        "audio_id": audio_id,
        "audio_url": f"/api/mv/digital/audio/{audio_id}",
        "duration_ms": info.duration_ms,
        "text": text,
        "speaker": speaker,
        "voice_library_id": voice_library_id or None,
        # 实际写入工作流的参数快照 + 被工作流忽略的请求参数（可追踪，不假装生效）
        "effective_params": {k: v for k, v in params.items() if not k.startswith("__")},
        "ignored_params": ignored_params,
    }


def _run_digital_audio_job(job_id: str, payload: dict) -> None:
    db = SessionLocal()
    try:
        result = _generate_digital_audio(payload, db, job_id)
    except Exception as exc:
        logger.exception("数字人口播音频生成失败: %s", job_id)
        detail = getattr(exc, "detail", None)
        message = detail.get("message") if isinstance(detail, dict) else str(exc)
        error_code = detail.get("code") if isinstance(detail, dict) else None
        mv_progress.update_digital_audio(
            job_id, status="failed", stage="生成失败", error=message, finished_at=time.time(),
        )
        audio_jobs.finish_error(db, job_id, error_message=message, error_code=error_code)
    else:
        mv_progress.update_digital_audio(
            job_id, status="succeeded", stage="音频已生成", result=result, finished_at=time.time(),
        )
        audio_path = mv_media.uploads_dir() / f"{result['audio_id']}.wav"
        audio_jobs.finish_success(
            db,
            job_id,
            result=result,
            audio_path=audio_path.name,
            audio_hash=_file_sha256(audio_path),
            duration_ms=int(result.get("duration_ms") or 0),
        )
    finally:
        db.close()


def _file_sha256(path: Path) -> str:
    import hashlib

    digest = hashlib.sha256()
    try:
        with path.open("rb") as handle:
            for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                digest.update(chunk)
    except OSError:
        return ""
    return digest.hexdigest()


@router.post("/digital/audio", status_code=202)
def generate_digital_audio(
    payload: dict,
    background_tasks: BackgroundTasks,
    db: Annotated[Session, Depends(get_db)],
) -> dict:
    voice_library_id = str((payload or {}).get("voice_library_id") or "").strip()
    speaker = str((payload or {}).get("speaker") or "").strip()
    # 预设音色（或没给 voice_library_id 时）必须再校验 speaker 属于当前 TTS 工作流
    needs_voice_check = voice_library_id == ""
    if voice_library_id:
        library = db.get(VoiceLibrary, voice_library_id)
        if library is None:
            raise biz_error(code="voice_library_not_found", http=404, message="全局音色不存在")
        if not library.enabled:
            raise biz_error(code="voice_library_disabled", http=409, message="全局音色已停用")
        voice = tts_params.resolve_library_voice(db, voice_library_id)
        workflow = tts_workflow.resolve_tts_workflow_for_voice(db, voice)
        if workflow is None:
            raise biz_error(code="no_matching_workflow", http=422, message="该音色来源没有可用的 TTS 工作流")
        if voice.mode == tts_params.VOICE_MODE_PRESET:
            needs_voice_check = True
            speaker = voice.voice_id
    else:
        workflow = tts_workflow.resolve_preset_workflow(db)
    if needs_voice_check and (
        not speaker or speaker not in tts_workflow.workflow_speakers(db, workflow)
    ):
        raise biz_error(code="digital_voice_invalid", http=422, message="请选择当前 TTS 工作流支持的音色")
    job_id = uuid.uuid4().hex
    mv_progress.start_digital_audio(job_id)
    # 落库后再排后台任务：后端重启后仍可查询状态与结果
    audio_jobs.create_job(db, job_id=job_id, request=payload or {})
    background_tasks.add_task(_run_digital_audio_job, job_id, payload)
    return {"job_id": job_id}


@router.get("/digital/audio/jobs/{job_id}")
def get_digital_audio_job(job_id: str, db: Annotated[Session, Depends(get_db)]) -> dict:
    row = audio_jobs.get_job(db, job_id)
    if row is None:
        # 兼容重启前只存在内存里的旧 job
        result = mv_progress.digital_audio_status(job_id)
        if result is None:
            raise biz_error(code="digital_audio_job_not_found", http=404, message="音频生成任务不存在或已过期")
        return result
    row = audio_jobs.recover_stale(db, row)
    payload_out = audio_jobs.serialize_job(row)
    live = mv_progress.digital_audio_status(job_id)
    if live is not None:
        payload_out["progress"] = live.get("progress")
        payload_out["prompt_id"] = live.get("prompt_id")
    else:
        payload_out["progress"] = 100 if row.status == "succeeded" else None
    return payload_out


@router.post("/digital/audio/jobs/{job_id}/cancel")
def cancel_digital_audio_job(job_id: str, db: Annotated[Session, Depends(get_db)]) -> dict:
    """显式取消音频任务：状态置 failed(cancelled)；已生成的草稿保留（可由用户重试）。"""
    row = audio_jobs.cancel_job(db, job_id)
    if row is None:
        raise biz_error(code="digital_audio_job_not_found", http=404, message="音频生成任务不存在或已过期")
    mv_progress.update_digital_audio(
        job_id, status="failed", stage="用户已取消", error="用户已取消", finished_at=time.time(),
    )
    return audio_jobs.serialize_job(row)


@router.get("/digital/audio/{audio_id}")
def get_digital_audio(audio_id: str):
    return _media_response(_digital_audio_path(audio_id), filename=None, fallback_type="audio/wav")


@router.get("/tasks")
def list_tasks(db: Annotated[Session, Depends(get_db)], limit: int | None = None, task_type: str | None = None) -> dict:
    tasks = service.list_tasks(db, limit=limit, task_type=task_type)
    return {
        "items": [
            service.serialize_task(t, service.list_segments(db, t.id), db) for t in tasks
        ]
    }


@router.post("/tasks", status_code=202)
def create_task(
    db: Annotated[Session, Depends(get_db)],
    theme: str | None = Form(default=None),
    lyrics: str | None = Form(default=None),
    audio: UploadFile | None = File(default=None),
    music_task_id: str | None = Form(default=None),
    generated_audio_id: str | None = Form(default=None),
    reference_images: list[UploadFile] | None = File(default=None),
    reference_roles: Annotated[list[str] | None, Form()] = None,
    avatar_profile_id: Annotated[str | None, Form()] = None,
    review_mode: str | None = Form(default=None),
    task_type: Annotated[str, Form()] = "mv",
    aspect_ratio: str = Form(default="16:9"),
    audio_ref_enabled: bool = Form(default=False),
    keep_bgm: bool = Form(default=False),
    expression_style: str = Form(default="natural"),
    singing_style: str = Form(default="pop"),
    singing_mood: str = Form(default="gentle"),
    motion_level: str = Form(default="subtle"),
    overwrite_oldest: bool = Form(default=False),
) -> dict:
    """上传音频（或选用音乐历史）+ 画面风格 + 歌词 + 可选参考图，创建 MV 任务。

    画面风格与歌词均必填；选用音乐历史且未显式传 lyrics 时自动使用该音乐歌词。
    音频校验、FFprobe 探测与 FFmpeg 切片均在短事务之外完成；切片在任务创建后
    移入任务目录（media_dir/mv/{task_id}/audio/）。同指纹且非进行中时复用原记录。
    """
    settings = get_settings()
    if not settings.mv_tool_enabled:
        raise biz_error(code="mv_tool_disabled", http=403, message="MV 工具未启用")

    task_type, aspect_ratio = service.validate_task_options(task_type, aspect_ratio)
    if task_type != "sing" and expression_style not in {"natural", "smile", "surprise_smile"}:
        raise biz_error(code="mv_expression_invalid", http=422, message="请选择有效的口播表情控制")
    refs = [item for item in (reference_images or []) if item is not None]
    role_list = [str(item or "").strip().lower() for item in (reference_roles or [])] or None
    avatar_profile_id = (avatar_profile_id or "").strip() or None
    avatar_specs: list[tuple[str, Path]] = []
    avatar_appearance = ""
    if avatar_profile_id:
        if task_type != "digital":
            raise biz_error(
                code="avatar_task_type_invalid", http=422, message="数字人档案仅用于数字人口播任务"
            )
        if refs:
            raise biz_error(
                code="avatar_reference_conflict",
                http=422,
                message="使用数字人档案时不要再单独上传参考图",
            )
        avatar = db.get(DigitalAvatarProfile, avatar_profile_id)
        if avatar is None or avatar.archived:
            raise biz_error(code="avatar_not_found", http=404, message="数字人档案不存在")
        avatar_specs = mv_avatars.resolve_reference_specs(avatar)
        if not avatar_specs:
            raise biz_error(
                code="avatar_portrait_required", http=422, message="该数字人档案缺少可用的人物素材"
            )
        role_list = [role for role, _path in avatar_specs]
        avatar_appearance = (avatar.visual_prompt or "").strip()[:2000]
        mv_refs.validate_manifest(
            [{"role": role, "path": str(path)} for role, path in avatar_specs],
            task_type=task_type,
        )
    elif task_type in {"digital", "sing"}:
        if not 1 <= len(refs) <= 3:
            raise biz_error(
                code="mv_reference_required",
                http=422,
                message="请上传参考图：1 张完整画面（composite），或人物图（portrait）+ 可选场景/道具图",
            )
        if task_type == "sing" and len(refs) > 2:
            raise biz_error(code="mv_reference_too_many", http=422, message="唱歌参考图最多 2 张")
        # 角色组合先按占位路径校验（不依赖上传顺序，也不信前端约束）
        placeholder = mv_refs.build_manifest(role_list, [f"ref-{index}" for index in range(len(refs))])
        mv_refs.validate_manifest(placeholder, task_type=task_type)
    if len(refs) > 3:
        raise biz_error(code="mv_reference_too_many", http=422, message="参考图最多 3 张")
    if review_mode is not None and review_mode not in {"manual", "auto"}:
        raise biz_error(code="mv_review_mode_invalid", http=422, message="母版审核方式仅支持 manual / auto")
    if task_type == "digital":
        review_mode = review_mode or "manual"
    else:
        review_mode = None

    audio_tmp: Path | None = None
    ref_tmp: list[tuple[Path, str]] = []
    slice_dir: Path | None = None
    music_title: str | None = None
    try:
        if audio is not None and audio.filename:
            max_bytes = settings.mv_digital_max_bytes if task_type == "digital" else settings.mv_audio_max_bytes
            audio_tmp, audio_hash, audio_size = mv_media.save_audio_upload(audio, max_bytes=max_bytes)
            audio_source = "upload"
        elif generated_audio_id and task_type == "digital":
            audio_tmp, audio_hash, audio_size = mv_media.copy_music_audio(
                _digital_audio_path(generated_audio_id),
                max_bytes=settings.mv_digital_max_bytes,
            )
            audio_source = "tts"
        elif music_task_id and task_type != "digital":
            music_task = music_service.get_task(db, music_task_id)
            if music_task.machine_id and music_task.machine_id != get_machine_id():
                raise biz_error(code="music_task_not_found", http=404, message="音乐任务不存在")
            if music_task.status != "succeeded" or not music_task.audio_path:
                raise biz_error(code="mv_audio_invalid", http=422, message="所选音乐尚未生成完成")
            source = stored_path(music_task.audio_path)
            audio_tmp, audio_hash, audio_size = mv_media.copy_music_audio(source)
            audio_source = "music"
            music_title = music_task.title
            if lyrics is None:
                lyrics = music_task.lyrics or ""
        else:
            message = "请上传音频或先生成口播音频" if task_type == "digital" else "请上传音频或选择一条音乐历史"
            raise biz_error(code="invalid_request", http=400, message=message)

        lyrics = service.validate_lyrics(lyrics) if task_type == "mv" else (
            service.validate_script(lyrics) if task_type == "digital" else (lyrics or "").strip()
        )
        theme = {"digital": "数字人口播", "sing": "唱歌视频"}.get(task_type) or service.validate_theme(theme or "")

        info = mv_media.probe_audio(audio_tmp)
        max_segments = settings.mv_digital_max_segments if task_type == "digital" else settings.mv_max_segments
        max_seconds = settings.mv_digital_max_seconds if task_type == "digital" else settings.mv_audio_max_seconds
        plan = mv_media.build_segment_plan(
            total_duration_ms=info.duration_ms,
            max_segments=max_segments,
            max_audio_seconds=max_seconds,
        )
        if len(plan) > int(max_segments):
            raise biz_error(
                code="mv_audio_too_long",
                http=422,
                message=f"音频过长，最多生成 {max_segments} 段，请裁短后重试",
            )

        if task_type == "sing":
            if len(refs) not in {1, 2}:
                raise biz_error(code="singing_reference_required", http=422, message="请上传 1 张场景人物融合图，或依次上传场景图、角色图")
            if singing_style not in singing._STYLE_PROMPTS or singing_mood not in singing._MOOD_PROMPTS or motion_level not in singing._MOTION_PROMPTS:
                raise biz_error(code="singing_control_invalid", http=422, message="演唱风格、情绪或动作幅度选项无效")
            adaptive = bool(getattr(settings, "mv_sing_adaptive_segments", False))
            lrc_captions = singing.parse_lrc_captions(lyrics, info.duration_ms)
            if lyrics.strip() and re.search(r"\[\d{1,3}:\d{2}", lyrics) and not lrc_captions:
                raise biz_error(code="singing_lrc_invalid", http=422, message="LRC 歌词时间轴无效或超出歌曲时长")
            plan, analysis = singing.build_singing_plan(
                audio_tmp, plan, lyrics, adaptive=adaptive,
            )
            theme = singing.singing_theme(singing_style, singing_mood, motion_level)
            expression_style = singing_mood
            for item in plan:
                item["description"] = singing.performance_prompt(
                    style=singing_style, mood=singing_mood, motion=motion_level, item=item, bpm=analysis["bpm"],
                )
            logger.info(
                "MV 唱歌切片 %s：%s",
                "自适应切点" if adaptive else "固定切点",
                [
                    {
                        "seq": item.get("seq"),
                        "start_ms": item["start_ms"],
                        "end_ms": item["end_ms"],
                        "boundary_source": item.get("boundary_source"),
                        "boundary_confidence": item.get("boundary_confidence"),
                        "boundary_shift_ms": item.get("boundary_shift_ms"),
                    }
                    for item in plan
                ],
            )
        elif task_type == "digital":
            for item in plan:
                item["description"] = "数字人口播：固定人物构图，嘴部开合与音频严格同步"
        else:
            # LLM 演化恰好 N 段描述：失败自动模板兜底，不阻塞任务创建。
            for item, description in zip(
                plan, mv_descriptions.generate_segment_descriptions(theme, plan, lyrics)
            ):
                item["description"] = description

        for item in refs:
            ref_tmp.append(mv_media.save_reference_upload(item))
        for _role, path in avatar_specs:
            ref_tmp.append(mv_media.save_reference_file(path))

        # 切片先写临时目录，避免长时间占用任务目录；创建成功后整体移入。
        slice_dir = mv_media.uploads_dir() / f"slices_{uuid.uuid4().hex}"
        mv_media.slice_audio(audio_tmp, slice_dir, plan)

        task = service.create_task(
            db,
            audio_tmp_path=audio_tmp,
            audio_hash=audio_hash,
            audio_source=audio_source,
            audio_duration_ms=info.duration_ms,
            audio_size_bytes=audio_size,
            theme=theme,
            lyrics=lyrics,
            reference_tmp_paths=ref_tmp,
            segment_seconds=service.SEGMENT_SECONDS,
            segment_frames=service.SEGMENT_FRAMES,
            segment_plan=plan,
            music_task_id=music_task_id,
            music_title=music_title,
            overwrite_oldest=overwrite_oldest,
            task_type=task_type,
            aspect_ratio=aspect_ratio,
            audio_ref_enabled=audio_ref_enabled or task_type in {"digital", "sing"},
            keep_bgm=keep_bgm,
            expression_style=expression_style if task_type in {"digital", "sing"} else "natural",
            reference_roles=role_list if task_type in {"digital", "sing"} else None,
            review_mode=review_mode,
            appearance_prompt=avatar_appearance,
        )

        dest = service.task_dir(task.id) / "audio"
        if dest.exists():
            shutil.rmtree(dest, ignore_errors=True)
        shutil.move(str(slice_dir), str(dest))
        slice_dir = None
        if generated_audio_id and task_type == "digital":
            # 草稿已被任务消费：不再受孤儿清理保护，记录消费去向
            audio_jobs.mark_consumed_by_audio_id(db, generated_audio_id, task.id)
        return service.serialize_task(task, service.list_segments(db, task.id), db)
    finally:
        if slice_dir is not None and slice_dir.exists():
            shutil.rmtree(slice_dir, ignore_errors=True)
        for path in [audio_tmp, *(path for path, _ in ref_tmp)]:
            if path is not None:
                try:
                    Path(path).unlink(missing_ok=True)
                except OSError:
                    pass


@router.get("/tasks/{task_id}")
def get_task(task_id: str, db: Annotated[Session, Depends(get_db)]) -> dict:
    task = service.get_task(db, task_id)
    return service.serialize_task(task, service.list_segments(db, task.id), db)


@router.delete("/tasks/{task_id}")
def delete_task(task_id: str, db: Annotated[Session, Depends(get_db)]) -> dict:
    service.delete_task(db, task_id)
    return {"ok": True, "task_id": task_id}


@router.post("/tasks/{task_id}/keyframes/confirm")
def confirm_keyframes(task_id: str, db: Annotated[Session, Depends(get_db)]) -> dict:
    task = service.confirm_keyframes(db, task_id)
    return service.serialize_task(task, service.list_segments(db, task.id), db)


@router.post("/tasks/{task_id}/keyframes/regenerate")
def regenerate_keyframes(
    task_id: str,
    db: Annotated[Session, Depends(get_db)],
    payload: dict | None = None,
) -> dict:
    force = bool((payload or {}).get("force"))
    task = service.regenerate_keyframes(db, task_id, force=force)
    return service.serialize_task(task, service.list_segments(db, task.id), db)


@router.post("/tasks/{task_id}/master/confirm")
def confirm_master(task_id: str, db: Annotated[Session, Depends(get_db)]) -> dict:
    """数字人口播母版确认：确认后才进入分段视频生成。"""
    task = service.confirm_master(db, task_id)
    return service.serialize_task(task, service.list_segments(db, task.id), db)


@router.post("/tasks/{task_id}/master/regenerate")
def regenerate_master(
    task_id: str,
    payload: dict | None = None,
    db: Session = Depends(get_db),
) -> dict:
    force = bool((payload or {}).get("force"))
    task = service.regenerate_master(db, task_id, force=force)
    return service.serialize_task(task, service.list_segments(db, task.id), db)


@router.post("/tasks/{task_id}/segments/{segment_id}/retry")
def retry_segment(
    task_id: str,
    segment_id: str,
    payload: dict | None = None,
    db: Session = Depends(get_db),
) -> dict:
    force = bool((payload or {}).get("force"))
    task = service.retry_segment(db, task_id, segment_id, force=force)
    return service.serialize_task(task, service.list_segments(db, task.id), db)


@router.post("/tasks/{task_id}/segments/{segment_id}/regenerate")
def regenerate_segment(
    task_id: str,
    segment_id: str,
    db: Annotated[Session, Depends(get_db)],
    payload: dict | None = None,
) -> dict:
    """重新生成单个已完成分段的视频（保留首帧与其他分段）。"""
    force = bool((payload or {}).get("force"))
    task = service.regenerate_segment(db, task_id, segment_id, force=force)
    return service.serialize_task(task, service.list_segments(db, task.id), db)


@router.post("/tasks/{task_id}/segments/retry-failed")
def retry_failed_segments(
    task_id: str,
    payload: dict | None = None,
    db: Session = Depends(get_db),
) -> dict:
    """一键重排全部失败分段并继续生成视频（复用已成功分段与已有首帧）。"""
    force = bool((payload or {}).get("force"))
    task = service.retry_failed_segments(db, task_id, force=force)
    return service.serialize_task(task, service.list_segments(db, task.id), db)


@router.post("/tasks/{task_id}/concat/retry")
def retry_concatenation(task_id: str, db: Session = Depends(get_db)) -> dict:
    """拼接阶段失败后重新拼接：复用已成功的分段视频，不再占用显卡。"""
    task = service.retry_concatenation(db, task_id)
    return service.serialize_task(task, service.list_segments(db, task.id), db)


@router.post("/tasks/{task_id}/cancel")
def cancel_task(task_id: str, db: Session = Depends(get_db)) -> dict:
    task, remote = service.cancel_task(db, task_id)
    for item in remote:
        try:
            ComfyUIClient(item["instance_url"]).cancel_prompt(item["prompt_id"])
        except ComfyUIError as exc:  # 远端已结束 / 不可达：本地取消仍然生效
            logger.warning("MV 取消远端任务失败 %s: %s", item["prompt_id"], exc.message)
    return service.serialize_task(task, service.list_segments(db, task.id), db)


def _resolve_media(stored: str | None) -> Path | None:
    """把落库路径解析为绝对路径，并限制在 media_dir 内（防路径穿越）。"""
    if not stored:
        return None
    media_root = get_settings().media_dir.resolve()
    path = Path(stored_path(stored)).resolve()
    try:
        path.relative_to(media_root)
    except ValueError:
        return None
    return path if path.is_file() else None


def _media_response(
    path: Path, *, filename: str | None, fallback_type: str
) -> FileResponse:
    media_type = mimetypes.guess_type(path.name)[0] or fallback_type
    response = FileResponse(path, media_type=media_type, filename=filename)
    # 分段/成片可能在原 URL 上原地覆盖，禁用内容协商缓存，避免播放到旧版本。
    response.headers["Cache-Control"] = "no-store"
    return response


def _get_segment(db: Session, task_id: str, segment_id: str):
    task = service.get_task(db, task_id)
    for seg in service.list_segments(db, task.id):
        if seg.id == segment_id:
            return seg
    raise biz_error(code="mv_segment_not_found", http=404, message="MV 分段不存在")


@router.get("/tasks/{task_id}/audio")
def get_task_audio(task_id: str, download: int = 0, db: Session = Depends(get_db)):
    task = service.get_task(db, task_id)
    path = _resolve_media(task.audio_path)
    if path is None:
        raise biz_error(code="mv_audio_not_found", http=404, message="音频文件不存在")
    filename = f"mv_{task.id}{path.suffix or '.wav'}" if download else None
    return _media_response(path, filename=filename, fallback_type="audio/mpeg")


@router.get("/tasks/{task_id}/references/{index}")
def get_reference(task_id: str, index: int, db: Session = Depends(get_db)):
    task = service.get_task(db, task_id)
    paths = service.reference_paths(task)
    if index < 0 or index >= len(paths):
        raise biz_error(code="mv_reference_not_found", http=404, message="参考图不存在")
    path = _resolve_media(paths[index])
    if path is None:
        raise biz_error(code="mv_reference_not_found", http=404, message="参考图不存在")
    return _media_response(path, filename=None, fallback_type="image/png")


@router.get("/tasks/{task_id}/assets/{asset_id}/image")
def get_task_asset_image(task_id: str, asset_id: str, db: Session = Depends(get_db)):
    service.get_task(db, task_id)
    asset = db.get(MvAsset, asset_id)
    if asset is None or asset.task_id != task_id:
        raise biz_error(code="mv_asset_not_found", http=404, message="形象资产不存在")
    path = _resolve_media(asset.image_path)
    if path is None:
        raise biz_error(code="mv_asset_not_found", http=404, message="形象资产图不存在")
    return _media_response(path, filename=None, fallback_type="image/png")


@router.get("/tasks/{task_id}/segments/{segment_id}/keyframe")
def get_segment_keyframe(
    task_id: str, segment_id: str, db: Session = Depends(get_db)
):
    seg = _get_segment(db, task_id, segment_id)
    path = _resolve_media(seg.keyframe_path)
    if path is None:
        raise biz_error(code="mv_keyframe_not_found", http=404, message="关键帧不存在")
    return _media_response(path, filename=None, fallback_type="image/png")


@router.get("/tasks/{task_id}/segments/{segment_id}/video")
def get_segment_video(
    task_id: str, segment_id: str, download: int = 0, db: Session = Depends(get_db)
):
    seg = _get_segment(db, task_id, segment_id)
    path = _resolve_media(seg.video_path)
    if path is None:
        raise biz_error(code="mv_video_not_found", http=404, message="分段视频不存在")
    filename = f"mv_{seg.id}{path.suffix or '.mp4'}" if download else None
    return _media_response(path, filename=filename, fallback_type="video/mp4")


class SingingLrcBody(BaseModel):
    lyrics: str = Field(min_length=1, max_length=50000)


@router.post("/tasks/{task_id}/captions/lrc")
def burn_singing_lrc(
    task_id: str, payload: SingingLrcBody, db: Annotated[Session, Depends(get_db)]
) -> dict:
    task = service.burn_singing_lrc(db, task_id, payload.lyrics)
    return service.serialize_task(task, service.list_segments(db, task.id), db)


@router.get("/tasks/{task_id}/output")
def get_task_output(task_id: str, download: int = 0, db: Session = Depends(get_db)):
    task = service.get_task(db, task_id)
    path = _resolve_media(task.output_path)
    if path is None:
        raise biz_error(code="mv_output_not_found", http=404, message="成片不存在或尚未生成")
    filename = f"mv_{task.id}.mp4" if download else None
    return _media_response(path, filename=filename, fallback_type="video/mp4")


class DigitalPlanBody(BaseModel):
    """口播文案 → 语义分镜计划请求（不落库，用于创建前的预览与编辑）。"""

    script_text: str = Field(min_length=1, max_length=5000)
    duration_ms: int = Field(gt=0, le=3_600_000)
    global_style: str | None = None
    use_llm: bool = True


@router.post("/digital/plan")
def digital_plan(payload: DigitalPlanBody) -> dict:
    """生成数字人口播语义分镜（LLM 失败自动回退主播模板；时间标注为估算）。"""
    script = service.validate_script(payload.script_text)
    llm = None
    if payload.use_llm:
        try:
            from app.integrations.llm import LLMClient

            llm = LLMClient()
        except Exception:  # noqa: BLE001 - 未配置模型时直接走回退模板
            llm = None
    plan = mv_digital_plan.plan_storyboard(
        script, payload.duration_ms, llm=llm, global_style=payload.global_style
    )
    captions = [
        {
            "text": shot["caption_text"],
            "start_ms": shot["start_ms"],
            "end_ms": shot["end_ms"],
            "source": "estimated",
            "enabled": True,
        }
        for shot in plan["shots"]
        if shot.get("caption_text")
    ]
    return {**plan, "captions": captions}


class StoryboardBody(BaseModel):
    shots: list[dict]
    captions: list[dict] | None = None


class ShotPatchBody(BaseModel):
    # 允许未知字段进入，由 storyboard_store 统一报 digital_shot_field_unsupported
    model_config = ConfigDict(extra="allow")

    shot_type: str | None = None
    start_ms: int | None = None
    end_ms: int | None = None
    script_text: str | None = None
    visual_brief: str | None = None
    caption_text: str | None = None


class CaptionItemBody(BaseModel):
    start_ms: int
    end_ms: int
    text: str
    enabled: bool = True
    source: str = "manual"


class CaptionListBody(BaseModel):
    captions: list[CaptionItemBody] = []


class CaptionPatchBody(BaseModel):
    # 未知字段交 storyboard_store 统一报 digital_caption_field_unsupported
    model_config = ConfigDict(extra="allow")

    text: str | None = None
    start_ms: int | None = None
    end_ms: int | None = None
    enabled: bool | None = None


def _digital_task_or_404(db: Session, task_id: str):
    task = service.get_task(db, task_id)
    if task.task_type != "digital":
        raise biz_error(code="digital_task_required", http=422, message="仅数字人口播任务支持分镜")
    return task


@router.get("/tasks/{task_id}/storyboard")
def get_storyboard(task_id: str, db: Annotated[Session, Depends(get_db)]) -> dict:
    task = _digital_task_or_404(db, task_id)
    return mv_storyboard_store.get_plan(db, task.id)


@router.put("/tasks/{task_id}/storyboard")
def put_storyboard(
    task_id: str, body: StoryboardBody, db: Annotated[Session, Depends(get_db)]
) -> dict:
    task = _digital_task_or_404(db, task_id)
    return mv_storyboard_store.save_plan(db, task, body.shots, body.captions)


@router.patch("/tasks/{task_id}/shots/{shot_id}")
def patch_shot(
    task_id: str,
    shot_id: str,
    body: ShotPatchBody,
    db: Annotated[Session, Depends(get_db)],
) -> dict:
    task = _digital_task_or_404(db, task_id)
    fields = {key: value for key, value in body.model_dump().items() if value is not None}
    return mv_storyboard_store.update_shot(db, task, shot_id, fields)


@router.post("/tasks/{task_id}/storyboard/plan")
def plan_task_storyboard(
    task_id: str,
    db: Annotated[Session, Depends(get_db)],
    use_llm: bool = True,
) -> dict:
    """为已有数字人口播任务生成并保存语义分镜（LLM 失败自动回退主播模板）。"""
    task = _digital_task_or_404(db, task_id)
    script = service.validate_script(task.lyrics or "")
    if not script:
        raise biz_error(
            code="digital_script_required", http=422, message="任务没有口播文案，无法生成分镜"
        )
    llm = None
    if use_llm:
        try:
            from app.integrations.llm import LLMClient

            llm = LLMClient()
        except Exception:  # noqa: BLE001 - 未配置模型时走回退模板
            llm = None
    plan = mv_digital_plan.plan_storyboard(script, int(task.audio_duration_ms or 0), llm=llm)
    if not plan["shots"]:
        raise biz_error(code="digital_timeline_invalid", http=422, message="任务缺少音频时长，无法生成分镜")
    saved = mv_storyboard_store.save_plan(db, task, plan["shots"], None)
    return {**saved, "source": plan["source"], "timeline_source": plan["timeline_source"],
            "global_visual_style": plan.get("global_visual_style") or ""}


@router.post("/tasks/{task_id}/storyboard/render")
def render_storyboard_timeline(
    task_id: str,
    db: Annotated[Session, Depends(get_db)],
    burn_captions: bool = True,
    allow_missing_materials: bool = False,
) -> dict:
    """按已保存分镜把手头素材装配成片（不重跑 H3 / 图片生成）。

    allow_missing_materials=true 时缺素材镜头用字幕占位卡顶替，仍输出带字幕成片。
    """
    task = _digital_task_or_404(db, task_id)
    return mv_digital_render.render_task_timeline(
        db, task, burn_captions=burn_captions, allow_missing_materials=allow_missing_materials
    )


def _run_digital_render_job(
    job_id: str,
    task_id: str,
    *,
    burn_captions: bool,
    allow_missing_materials: bool,
) -> None:
    db = SessionLocal()
    try:
        task = _digital_task_or_404(db, task_id)
        result = mv_digital_render.render_task_timeline(
            db,
            task,
            burn_captions=burn_captions,
            allow_missing_materials=allow_missing_materials,
            progress=lambda percent, stage: mv_progress.update_digital_render(
                job_id, percent=percent, stage=stage
            ),
        )
    except Exception as exc:
        logger.exception("数字人口播成片合成失败: %s", job_id)
        detail = getattr(exc, "detail", None)
        message = detail.get("message") if isinstance(detail, dict) else str(exc)
        error_code = detail.get("code") if isinstance(detail, dict) else None
        mv_progress.update_digital_render(
            job_id,
            status="failed",
            stage="合成失败",
            error=message,
            error_code=error_code,
            finished_at=time.time(),
        )
    else:
        mv_progress.update_digital_render(
            job_id,
            status="succeeded",
            stage="合成完成",
            percent=100,
            result=result,
            finished_at=time.time(),
        )
    finally:
        db.close()


@router.post("/tasks/{task_id}/storyboard/render/jobs", status_code=202)
def start_storyboard_render_job(
    task_id: str,
    background_tasks: BackgroundTasks,
    db: Annotated[Session, Depends(get_db)],
    burn_captions: bool = True,
    allow_missing_materials: bool = False,
) -> dict:
    """异步合成成片：立即返回 job_id，后台跑 FFmpeg 并上报阶段进度与倒计时。"""
    task = _digital_task_or_404(db, task_id)
    existing = mv_progress.running_digital_render_job(task.id)
    if existing is not None:
        return {"job_id": existing}
    job_id = uuid.uuid4().hex
    duration_ms = int(task.audio_duration_ms or 0)
    mv_progress.start_digital_render(
        job_id,
        task_id=task.id,
        estimated_total_s=10.0 + max(0.0, duration_ms / 1000.0 * 0.9),
    )
    background_tasks.add_task(
        _run_digital_render_job,
        job_id,
        task.id,
        burn_captions=burn_captions,
        allow_missing_materials=allow_missing_materials,
    )
    return {"job_id": job_id}


@router.get("/tasks/{task_id}/storyboard/render/jobs/{job_id}")
def get_storyboard_render_job(
    task_id: str,
    job_id: str,
    db: Annotated[Session, Depends(get_db)],
) -> dict:
    task = _digital_task_or_404(db, task_id)
    status = mv_progress.digital_render_status(job_id)
    if status is None or status["task_id"] != task.id:
        raise biz_error(
            code="digital_render_job_not_found",
            http=404,
            message="合成任务不存在或已失效，请重新合成",
        )
    return status


@router.post("/tasks/{task_id}/storyboard/confirm")
def confirm_storyboard(task_id: str, db: Annotated[Session, Depends(get_db)]) -> dict:
    """确认分镜关口：awaiting_storyboard_review → concatenating（开始合成成片）。"""
    task = _digital_task_or_404(db, task_id)
    task = service.confirm_storyboard(db, task.id)
    return service.serialize_task(task, service.list_segments(db, task.id), db)


@router.get("/tasks/{task_id}/storyboard/readiness")
def storyboard_readiness(task_id: str, db: Annotated[Session, Depends(get_db)]) -> dict:
    """渲染前逐镜头体检：缺哪些素材、哪些镜头可单镜重试。"""
    task = _digital_task_or_404(db, task_id)
    return mv_digital_render.shot_readiness(db, task)


@router.post("/tasks/{task_id}/shots/{shot_id}/retry")
def retry_shot(
    task_id: str,
    shot_id: str,
    db: Annotated[Session, Depends(get_db)],
    payload: dict | None = None,
) -> dict:
    """单镜头重试：插图镜头缺图 → 重新生成配图；主播镜头 → 重试失败的视频分段。"""
    task = _digital_task_or_404(db, task_id)
    force = bool((payload or {}).get("force"))
    result = mv_digital_render.retry_shot_material(db, task, shot_id, force=force)
    db.refresh(task)
    return {**result, "readiness": mv_digital_render.shot_readiness(db, task)}


@router.post("/tasks/{task_id}/shots/{shot_id}/image/generate")
def generate_shot_image(
    task_id: str,
    shot_id: str,
    db: Annotated[Session, Depends(get_db)],
) -> dict:
    """镜头级重绘：为单个 broll_image 镜头生成/重新生成插图（新图成功前保留旧图）。"""
    task = _digital_task_or_404(db, task_id)
    shot = mv_storyboard_store.get_shot(db, task.id, shot_id)
    from app.mv import broll as mv_broll

    try:
        mv_broll.generate_shot_broll_image(db, task, shot)
    except HTTPException:
        raise
    except Exception as exc:
        raise biz_error(
            code="comfy_unreachable", http=502, message=f"镜头 {shot.seq} 配图生成失败：{exc}"
        ) from exc
    return mv_storyboard_store.serialize_shot(shot)


@router.post("/tasks/{task_id}/shots/{shot_id}/image")
def upload_shot_image(
    task_id: str,
    shot_id: str,
    db: Annotated[Session, Depends(get_db)],
    file: Annotated[UploadFile, File()],
) -> dict:
    """为分镜镜头上传图片素材（B-roll 用），落到任务目录并绑定到镜头。"""
    task = _digital_task_or_404(db, task_id)
    shot = mv_storyboard_store.get_shot(db, task.id, shot_id)
    if shot.shot_type == "presenter":
        raise biz_error(
            code="digital_shot_material_invalid", http=422, message="主播镜头不支持绑定图片素材"
        )
    suffix = Path(str(file.filename or "")).suffix.lower() or ".png"
    if suffix not in {".png", ".jpg", ".jpeg", ".webp"}:
        raise biz_error(code="mv_reference_invalid", http=422, message="图片格式不支持，仅接受 jpg / png / webp")
    temp_dir = service.task_dir(task.id) / "shots"
    temp_dir.mkdir(parents=True, exist_ok=True)
    tmp = temp_dir / f"{shot.id}{suffix}"
    content = file.file.read() if file.file is not None else b""
    if not content:
        raise biz_error(code="mv_reference_invalid", http=422, message="图片为空")
    if len(content) > mv_media.REFERENCE_MAX_BYTES:
        raise biz_error(code="file_too_large", http=413, message="图片超过单张上限（10MB）")
    tmp.write_bytes(content)
    try:
        mv_media._validate_reference_image(tmp)
    except Exception:
        tmp.unlink(missing_ok=True)
        raise
    mv_storyboard_store.set_shot_material(db, task.id, shot.id, image_path=tmp.as_posix())
    return mv_storyboard_store.serialize_shot(shot)


@router.get("/tasks/{task_id}/shots/{shot_id}/image")
def get_shot_image(task_id: str, shot_id: str, db: Annotated[Session, Depends(get_db)]):
    task = _digital_task_or_404(db, task_id)
    shot = mv_storyboard_store.get_shot(db, task.id, shot_id)
    if not shot.image_path:
        raise biz_error(code="digital_shot_image_not_found", http=404, message="该镜头没有图片素材")
    path = stored_path(shot.image_path)
    if not path.is_file():
        raise biz_error(code="digital_shot_image_not_found", http=404, message="镜头图片素材缺失")
    return FileResponse(path)


@router.post("/tasks/{task_id}/captions/align")
def align_task_captions(task_id: str, db: Annotated[Session, Depends(get_db)]) -> dict:
    """按口播原文与音频停顿重新对齐整条字幕轨（不改分镜，字幕与口播逐字对应）。"""
    task = _digital_task_or_404(db, task_id)
    script = service.validate_script(task.lyrics or "")
    if not script:
        raise biz_error(code="digital_script_required", http=422, message="任务没有口播文案，无法对齐字幕")
    duration = int(task.audio_duration_ms or 0)
    if duration <= 0:
        raise biz_error(code="digital_timeline_invalid", http=422, message="任务缺少音频时长，无法对齐字幕")
    audio = mv_digital_render._resolve_path(task.audio_path)
    if audio is not None and not audio.is_file():
        audio = None
    rebuilt = caption_timeline.build_aligned_captions(
        script,
        duration,
        audio,
        max_chars=caption_timeline.max_chars_for_aspect(getattr(task, "aspect_ratio", None)),
    )
    if not rebuilt:
        raise biz_error(code="digital_caption_align_failed", http=422, message="字幕对齐失败，请检查口播文案")
    return mv_storyboard_store.save_captions(db, task, rebuilt)


@router.put("/tasks/{task_id}/captions")
def replace_captions(
    task_id: str,
    body: CaptionListBody,
    db: Annotated[Session, Depends(get_db)],
) -> dict:
    """整轨替换字幕（校验时间合法/不越界/不重叠）。"""
    task = _digital_task_or_404(db, task_id)
    return mv_storyboard_store.save_captions(db, task, [item.model_dump() for item in body.captions])


@router.patch("/tasks/{task_id}/captions/{caption_id}")
def patch_caption(
    task_id: str,
    caption_id: str,
    body: CaptionPatchBody,
    db: Annotated[Session, Depends(get_db)],
) -> dict:
    """单条字幕局部修改（text / start_ms / end_ms / enabled），整轨重校验。"""
    task = _digital_task_or_404(db, task_id)
    return mv_storyboard_store.update_caption(db, task, caption_id, body.model_dump(exclude_unset=True))


@router.post("/tasks/{task_id}/storyboard/broll-images")
def generate_broll_images(task_id: str, db: Annotated[Session, Depends(get_db)]) -> dict:
    """给缺少图片的 broll_image 镜头发起一次批量补图（Qwen-Image 文生图）。"""
    task = _digital_task_or_404(db, task_id)
    from app.mv import broll as mv_broll

    try:
        filled = mv_broll.fill_task_broll_images(db, task)
    except Exception as exc:
        raise biz_error(
            code="comfy_unreachable", http=502, message=f"B-roll 补图失败：{exc}"
        ) from exc
    plan = mv_storyboard_store.get_plan(db, task.id)
    return {**plan, "filled_seqs": filled}
