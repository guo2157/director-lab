"""单集资产库一键匹配自定义音色。

规则：
- 已有音色配置的角色直接跳过；
- 角色在系列公共资产库已有对应角色音色时直接沿用（已有试听音频则复制成本集缓存，可直接试听）；
- 公共库没有音色时用 LLM 生成提示词音色，落库单集 VoiceProfile 并排队试听，
  同时把音色写回公共库对应角色条目，试听音频生成后回填公共库试听；
- 独立单集（不属于任何系列）没有公共库可查/可写，仅生成本集音色。
"""
from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import Character, Job, Project, SeriesEpisode, VoiceProfile, ids
from app.services import errors, tts_params, tts_workflow
from app.services.series import library_service, library_voice_design
from app.services.style_config import VISUAL_STYLES, normalize_style_config

VOICE_MODEL_DESIGN = "Qwen/Qwen3-TTS-12Hz-1.7B-VoiceDesign"
# 与单集音色抽屉/试听接口的默认试听文本保持一致，便于生成后直接命中试听缓存
PREVIEW_TEXT = "你好，这是音色试听。"


def match_project_design_voices(
    db: Session,
    *,
    project_id: str,
    character_ids: list[str] | None = None,
) -> dict[str, Any]:
    project = db.get(Project, project_id)
    if project is None:
        raise errors.project_not_found()

    characters = list(
        db.execute(
            select(Character)
            .where(Character.project_id == project_id)
            .order_by(Character.created_at.asc(), Character.id.asc())
        )
        .scalars()
        .all()
    )
    if character_ids:
        wanted = set(character_ids)
        characters = [c for c in characters if c.id in wanted]

    skipped: list[dict[str, Any]] = []
    if not characters:
        return _result([], skipped, {}, 0, 0)

    existing_character_ids = set(
        db.execute(
            select(VoiceProfile.character_id).where(
                VoiceProfile.character_id.in_([c.id for c in characters])
            )
        )
        .scalars()
        .all()
    )
    pending: list[Character] = []
    for ch in characters:
        if ch.id in existing_character_ids:
            skipped.append(
                {"character_id": ch.id, "name": ch.name, "reason": "已存在音色"}
            )
        else:
            pending.append(ch)

    if not pending:
        return _result([], skipped, {}, 0, 0)

    series_id = _project_series_id(db, project_id)
    library_item_by_char: dict[str, Any] = {}
    inherited_ids: set[str] = set()
    generated_chars: list[Character] = []
    for ch in pending:
        item = (
            library_service.find_library_character_item(
                db, series_id=series_id, character=ch
            )
            if series_id
            else None
        )
        if item is not None:
            library_item_by_char[ch.id] = item
        if item is not None and library_service.library_voice_available(item):
            inherited_ids.add(ch.id)
        else:
            generated_chars.append(ch)

    settings = project.settings if isinstance(project.settings, dict) else {}
    language = tts_params.normalize_tts_lang(settings.get("language") or "Chinese")

    wf = None
    designs: dict[str, dict[str, Any]] = {}
    if generated_chars:
        wf = tts_workflow.resolve_design_workflow(db)
        if wf is None:
            raise errors.biz_error(
                code="voice_design_workflow_missing",
                http=422,
                message="当前没有可用的提示词生成音色工作流，请先在设置中导入",
            )
        style_cfg = normalize_style_config(settings.get("style_config"))
        genre = "、".join(style_cfg.get("genre_tags") or []) or None
        visual_style = VISUAL_STYLES.get(style_cfg.get("visual_style")) or {}
        style = visual_style.get("label")
        designs = library_voice_design.generate_library_voice_designs(
            series_name=project.name or "",
            genre=genre,
            style=style,
            language=language,
            characters=[
                {
                    "item_id": ch.id,
                    "name": ch.name,
                    "description": (ch.description or "")[:2000],
                    "traits": (ch.traits or "")[:1000],
                }
                for ch in generated_chars
            ],
        )

    seed = library_voice_design.DEFAULT_VOICE_SEED
    matched: list[dict[str, Any]] = []
    jobs: dict[str, str] = {}
    inherited_count = 0
    generated_count = 0
    for ch in pending:
        item = library_item_by_char.get(ch.id)
        if ch.id in inherited_ids:
            vp = library_service.inherit_library_voice_to_character(
                db,
                item=item,
                character=ch,
                match_reason="沿用系列公共资产库音色",
            )
            if vp is None:
                skipped.append(
                    {"character_id": ch.id, "name": ch.name, "reason": "公共库音色不可用"}
                )
                continue
            preview_cached = library_service.apply_library_audition_preview(
                db, item=item, profile=vp, preview_text=PREVIEW_TEXT
            )
            job_id: str | None = None
            if not preview_cached:
                preview_wf = tts_workflow.resolve_tts_workflow_for_voice(db, vp, None)
                if preview_wf is not None:
                    job_id = _enqueue_preview_job(
                        db,
                        project_id=project_id,
                        vp=vp,
                        workflow_id=preview_wf.id,
                        text=PREVIEW_TEXT,
                    )
                    jobs[ch.id] = job_id
            inherited_count += 1
            matched.append(
                {
                    "character_id": ch.id,
                    "name": ch.name,
                    "voice_profile_id": vp.id,
                    "voice_mode": vp.mode,
                    "voice_id": vp.voice_id,
                    "voice_name": vp.voice_name,
                    "language": vp.language,
                    "design_prompt": (
                        vp.default_instruct if vp.mode == tts_params.VOICE_MODE_DESIGN else None
                    ),
                    "seed": vp.voice_seed,
                    "preview_text": PREVIEW_TEXT,
                    "preview_cached": preview_cached,
                    "source": "library",
                    "library_synced": True,
                    "library_item_id": item.id,
                    "job_id": job_id,
                }
            )
            continue

        design = designs[ch.id]
        vp = VoiceProfile(
            id=ids.voice_profile_id(),
            project_id=project_id,
            character_id=ch.id,
            voice_provider="qwen3_tts",
            mode=tts_params.VOICE_MODE_DESIGN,
            voice_model=VOICE_MODEL_DESIGN,
            voice_id=f"design_{ch.id[-12:]}",
            voice_name=design["voice_name"],
            language=language,
            speed=1.0,
            pitch=None,
            default_emotion="neutral",
            default_instruct=design["design_prompt"],
            voice_library_id=None,
            voice_reference_asset_id=None,
            voice_reference_text=None,
            voice_seed=seed,
            approved=True,
            enabled=True,
            is_default=True,
            is_locked=False,
            source="ai",
            match_reason="一键匹配自定义音色",
            preview_asset_id=None,
            preview_text=None,
            preview_signature=None,
        )
        db.add(vp)
        db.flush()

        snapshot_extra: dict[str, Any] = {}
        if item is not None:
            library_service.apply_library_design_snapshot(
                item,
                voice_name=design["voice_name"],
                design_prompt=design["design_prompt"],
                language=language,
                seed=seed,
                audition_text=PREVIEW_TEXT,
            )
            # 单集试听任务完成后，执行器会顺带把同一份试听音频回填公共库角色
            snapshot_extra = {
                "library_voice_audition": True,
                "series_id": series_id,
                "library_item_id": item.id,
                "voice_source": "design",
                "voice_design_prompt": design["design_prompt"],
                "voice_language": language,
                "voice_seed": seed,
                "audition_text": PREVIEW_TEXT,
            }

        jobs[ch.id] = _enqueue_preview_job(
            db,
            project_id=project_id,
            vp=vp,
            workflow_id=wf.id,
            text=PREVIEW_TEXT,
            snapshot_extra=snapshot_extra,
        )
        generated_count += 1
        matched.append(
            {
                "character_id": ch.id,
                "name": ch.name,
                "voice_profile_id": vp.id,
                "voice_mode": vp.mode,
                "voice_id": vp.voice_id,
                "voice_name": vp.voice_name,
                "language": vp.language,
                "design_prompt": vp.default_instruct,
                "seed": seed,
                "preview_text": PREVIEW_TEXT,
                "preview_cached": False,
                "source": "generated",
                "library_synced": item is not None,
                "library_item_id": item.id if item is not None else None,
                "job_id": jobs[ch.id],
            }
        )

    db.commit()
    return _result(
        matched,
        skipped,
        jobs,
        inherited_count,
        generated_count,
    )


def _project_series_id(db: Session, project_id: str) -> str | None:
    return db.execute(
        select(SeriesEpisode.series_id)
        .where(SeriesEpisode.project_id == project_id)
        .order_by(SeriesEpisode.created_at.asc(), SeriesEpisode.id.asc())
    ).scalars().first()


def _result(
    matched: list[dict[str, Any]],
    skipped: list[dict[str, Any]],
    jobs: dict[str, str],
    inherited: int,
    generated: int,
) -> dict[str, Any]:
    return {
        "matched": matched,
        "skipped": skipped,
        "jobs": jobs,
        "total": len(matched),
        "inherited": inherited,
        "generated": generated,
        "batch_id": f"vmb_{uuid.uuid4().hex[:12]}" if matched else None,
    }


def _enqueue_preview_job(
    db: Session,
    *,
    project_id: str,
    vp: VoiceProfile,
    workflow_id: str,
    text: str,
    snapshot_extra: dict[str, Any] | None = None,
) -> str:
    params = tts_params.build_preview_params(vp, text)
    snapshot: dict[str, Any] = {
        "voice_preview": True,
        "voice_profile_id": vp.id,
        "preview_signature": tts_params.preview_signature(vp, text),
        "preview_text": text,
    }
    if snapshot_extra:
        snapshot.update(snapshot_extra)
    job = Job(
        id=ids.job_id(),
        project_id=project_id,
        shot_id=None,
        job_type="generate_audio",
        status="queued",
        workflow_id=workflow_id,
        params=params,
        input_snapshot=snapshot,
        priority=50,
        created_at=datetime.now(),
    )
    db.add(job)
    return job.id
