"""系列公共素材库：人工收录 + 同名自动引入。

职责边界：
- `promote_asset`：把某一集 Project 的角色/场景/道具资产复制成系列私有图片快照，
  一条记录 = 名称 + 类型 + 一张图；不建立跨集身份、不维护变体与使用关系。
- `import_matches_for_project`：以**本集项目实体**为单位，按“类型 + 规范化名称”
  精确同名复制公共库图片到本集 Project，并挂到实体指针（仅当指针为空）。
- 引入是快照复制：之后公共库或本集任意一方换图，都不会影响另一方。

纪律：
1. 不做名称模糊匹配，不按名称新建公共条目；收录必须人工触发。
2. 不覆盖本集已生成或已手动选择的资产（指针非空即跳过）。
3. 幂等：同一集重复解析/重复引入不会产生重复资产行。
4. 删除公共库条目只删记录与索引，已引入的集与本集媒体文件保留。
"""
from __future__ import annotations

import shutil
import subprocess
import uuid
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from fastapi import HTTPException
from sqlalchemy import func
from sqlalchemy.orm import Session

from app.core.config import get_settings, stored_path
from app.models import (
    Asset,
    AudioSegment,
    Character,
    Job,
    Project,
    Prop,
    Scene,
    Series,
    SeriesAsset,
    SeriesEntityBinding,
    SeriesEpisode,
    SeriesLibraryAsset,
    VoiceLibrary,
    VoiceProfile,
    ids,
)
from app.models.series_library import SERIES_LIBRARY_ASSET_TYPES
from app.services import errors
from app.services.character_alias import split_entity_alias
from app.services.series import asset_gate_service
from app.services.series.asset_library_service import (
    _attach_asset_to_entity,
    normalize_name,
)

_ENTITY_MODEL = {"character": Character, "scene": Scene, "prop": Prop}
_ENTITY_POINTER = {
    "character": "portrait_asset_id",
    "scene": "baseline_asset_id",
    "prop": "anchor_asset_id",
}
_ENTITY_NAME_COLUMN = {"character": "name", "scene": "title", "prop": "name"}
_TYPE_LABEL = {"character": "角色", "scene": "场景", "prop": "道具"}


def _now() -> datetime:
    return datetime.now().replace(microsecond=0)


def _abs_path(file_path: str | None) -> Path | None:
    if not file_path:
        return None
    path = stored_path(file_path)
    if not path.is_absolute():
        path = Path.cwd() / path
    return path


def _stored_rel(path: Path) -> str:
    try:
        return str(path.relative_to(Path.cwd())).replace("\\", "/")
    except ValueError:
        return str(path).replace("\\", "/")


def _absolute_thumb(thumb: str | None) -> str | None:
    """缩略图路径可能是相对路径；统一存成与 file_path 同口径的相对路径。"""
    if not thumb:
        return None
    path = stored_path(thumb)
    if not path.is_absolute():
        path = Path.cwd() / path
    if not path.exists():
        return None
    return _stored_rel(path)


def _file_stamp(item: SeriesLibraryAsset) -> int:
    """图片副本版本号：替换图片会刷新 mtime，前端据此拿到新 URL 并安全长缓存。"""
    stamps: list[int] = []
    for raw in (item.thumb_path, item.file_path):
        path = _abs_path(raw)
        if path is None:
            continue
        try:
            stamps.append(path.stat().st_mtime_ns)
        except OSError:
            continue
    return max(stamps) if stamps else 0


def _source_payload(source: Asset | None) -> dict[str, Any] | None:
    if source is None:
        return None
    stamp = int(source.updated_at.timestamp()) if source.updated_at else 0
    return {
        "id": source.id,
        "project_id": source.project_id,
        "asset_type": source.asset_type,
        "name": source.name,
        "version": source.version,
        "status": "current",
        "file_path": source.file_path,
        "thumb_path": source.thumb_path,
        "url": f"/api/assets/{source.id}/file?v={stamp}",
        "thumb_url": f"/api/assets/{source.id}/file?thumb=true&v={stamp}",
        "locked": False,
        "created_at": source.updated_at.isoformat() if source.updated_at else "",
        "updated_at": source.updated_at.isoformat() if source.updated_at else "",
    }


_VOICE_REF_SUFFIXES = (".mp3", ".wav", ".flac", ".m4a")
_VOICE_REF_MAX_BYTES = 20 * 1024 * 1024
_VOICE_REF_MIN_MS = 3000
_VOICE_REF_MAX_MS = 30000
_VOICE_SOURCE_LABELS = {"preset": "系统预设", "clone": "参考音频克隆", "design": "提示词生成"}


def _voice_source(item: SeriesLibraryAsset) -> str | None:
    """公共库角色音色来源；兼容旧数据（仅存 voice_library_id/voice_id → preset）。"""
    if item.asset_type != "character":
        return None
    if item.voice_mode in _VOICE_SOURCE_LABELS:
        return item.voice_mode
    if item.voice_library_id or item.voice_id:
        return "preset"
    return None


def _voice_reference_file(item: SeriesLibraryAsset) -> Path | None:
    path = _abs_path(item.voice_reference_path)
    if path is None or not path.exists() or not path.is_file():
        return None
    return path


def _voice_audition_file(item: SeriesLibraryAsset) -> Path | None:
    path = _abs_path(item.voice_audition_path)
    if path is None or not path.exists() or not path.is_file():
        return None
    return path


def _voice_payload(item: SeriesLibraryAsset) -> dict[str, Any] | None:
    if item.asset_type != "character":
        return None
    source = _voice_source(item)
    if source is None:
        return None
    ref_path = _voice_reference_file(item)
    ref_stamp = 0
    if ref_path is not None:
        try:
            ref_stamp = ref_path.stat().st_mtime_ns
        except OSError:
            ref_stamp = 0
    audition_path = _voice_audition_file(item)
    audition_stamp = 0
    if audition_path is not None:
        try:
            audition_stamp = audition_path.stat().st_mtime_ns
        except OSError:
            audition_stamp = 0
    return {
        "mode": source,
        "voice_library_id": item.voice_library_id,
        "voice_id": item.voice_id,
        "voice_name": item.voice_name or item.voice_id or _VOICE_SOURCE_LABELS.get(source),
        "language": item.voice_language,
        "design_prompt": item.voice_design_prompt,
        "seed": item.voice_seed,
        "reference_text": item.voice_reference_text,
        "reference_duration_ms": item.voice_reference_duration_ms,
        "reference_audio_url": (
            f"/api/series/{item.series_id}/library/{item.id}/voice/reference?v={ref_stamp}"
            if ref_path is not None
            else None
        ),
        "audition_text": item.voice_audition_text,
        "audition_audio_url": (
            f"/api/series/{item.series_id}/library/{item.id}/voice/audition?v={audition_stamp}"
            if audition_path is not None
            else None
        ),
    }


def _voice_draft_dir(series_id: str, item_id: str) -> Path:
    return (
        Path(get_settings().media_dir)
        / "series_library_voice_drafts"
        / series_id
        / item_id
    )


def _voice_permanent_dir(series_id: str, item_id: str) -> Path:
    return (
        Path(get_settings().media_dir)
        / "series_library_voice"
        / series_id
        / item_id
    )


def _voice_audition_dir(series_id: str, item_id: str) -> Path:
    return (
        Path(get_settings().media_dir)
        / "series_library_voice_auditions"
        / series_id
        / item_id
    )


def _draft_file_path(series_id: str, item_id: str, token: str | None) -> Path | None:
    name = (token or "").strip()
    if not name or Path(name).name != name:
        return None
    if Path(name).suffix.lower() not in _VOICE_REF_SUFFIXES:
        return None
    return _voice_draft_dir(series_id, item_id) / name


def _probe_duration_ms(path: Path) -> int | None:
    try:
        proc = subprocess.run(
            [
                "ffprobe",
                "-v",
                "error",
                "-show_entries",
                "format=duration",
                "-of",
                "default=noprint_wrappers=1:nokey=1",
                str(path),
            ],
            capture_output=True,
            text=True,
            timeout=15,
        )
        if proc.returncode != 0:
            return None
        return int(round(float(proc.stdout.strip()) * 1000))
    except Exception:  # noqa: BLE001 - 探测失败按无效音频处理
        return None


def _validate_reference_duration(duration_ms: int | None) -> int:
    if duration_ms is None:
        raise errors.invalid_request("无法识别音频时长，请上传 mp3 / wav / flac / m4a 文件")
    if duration_ms < _VOICE_REF_MIN_MS or duration_ms > _VOICE_REF_MAX_MS:
        secs = duration_ms / 1000
        raise errors.invalid_request(
            f"参考音频需在 3–30 秒之间（当前 {secs:.1f} 秒）"
        )
    return duration_ms


def _delete_item_voice_reference(item: SeriesLibraryAsset) -> None:
    path = _abs_path(item.voice_reference_path)
    if path is not None:
        try:
            if path.exists():
                path.unlink()
        except OSError:
            pass


def _delete_item_voice_audition(item: SeriesLibraryAsset) -> None:
    path = _abs_path(item.voice_audition_path)
    if path is not None:
        try:
            if path.exists():
                path.unlink()
        except OSError:
            pass


def _clear_item_voice_audition(item: SeriesLibraryAsset) -> None:
    _delete_item_voice_audition(item)
    item.voice_audition_path = None
    item.voice_audition_text = None


def _clear_item_voice(item: SeriesLibraryAsset) -> None:
    _delete_item_voice_reference(item)
    _clear_item_voice_audition(item)
    item.voice_mode = None
    item.voice_library_id = None
    item.voice_id = None
    item.voice_name = None
    item.voice_language = None
    item.voice_design_prompt = None
    item.voice_seed = None
    item.voice_reference_path = None
    item.voice_reference_text = None
    item.voice_reference_duration_ms = None


def _store_reference_file(
    series_id: str, item_id: str, source: Path, *, move: bool = False
) -> tuple[str, int]:
    duration = _validate_reference_duration(_probe_duration_ms(source))
    target_dir = _voice_permanent_dir(series_id, item_id)
    target_dir.mkdir(parents=True, exist_ok=True)
    target = target_dir / f"reference{source.suffix.lower()}"
    for old in target_dir.glob("reference.*"):
        if old != target:
            try:
                old.unlink()
            except OSError:
                pass
    if move:
        shutil.move(str(source), target)
    else:
        shutil.copy2(source, target)
    return _stored_rel(target), duration


def save_voice_reference_draft(
    db: Session, *, series_id: str, item_id: str, data: bytes, filename: str | None
) -> dict[str, Any]:
    """上传参考音频到草稿区，返回 token；保存音色时才转正。"""
    item = get_item(db, series_id, item_id)
    if item.asset_type != "character":
        raise errors.invalid_request("仅角色条目支持参考音频")
    suffix = Path(filename or "").suffix.lower()
    if suffix not in _VOICE_REF_SUFFIXES:
        raise errors.invalid_request("参考音频仅支持 mp3 / wav / flac / m4a")
    if not data:
        raise errors.invalid_request("参考音频文件为空")
    if len(data) > _VOICE_REF_MAX_BYTES:
        raise errors.invalid_request("参考音频不能超过 20MB")
    draft_dir = _voice_draft_dir(series_id, item_id)
    draft_dir.mkdir(parents=True, exist_ok=True)
    token = f"{uuid.uuid4().hex}{suffix}"
    path = draft_dir / token
    path.write_bytes(data)
    try:
        duration = _validate_reference_duration(_probe_duration_ms(path))
    except HTTPException:
        try:
            path.unlink()
        except OSError:
            pass
        raise
    return {
        "token": token,
        "original_name": filename or token,
        "size": len(data),
        "duration_ms": duration,
    }

def voice_reference_file(db: Session, *, series_id: str, item_id: str) -> Path:
    item = get_item(db, series_id, item_id)
    path = _voice_reference_file(item)
    if path is None:
        raise errors.biz_error(
            code="voice_reference_not_found", http=404, message="该角色音色没有参考音频"
        )
    return path


def voice_audition_file(db: Session, *, series_id: str, item_id: str) -> Path:
    item = get_item(db, series_id, item_id)
    path = _voice_audition_file(item)
    if path is None:
        raise errors.biz_error(
            code="voice_audition_not_found", http=404, message="该角色暂无可播放的试听音频"
        )
    return path


def save_voice_audition_from_job(
    db: Session, job: Any, created_assets: list[dict[str, Any]] | None
) -> bool:
    """生成任务成功后，把公共库角色的试听音频副本持久化到角色条目。

    仅当任务标记了 library_voice_audition、角色仍为提示词音色且方案未被改动时覆盖。
    """
    snapshot = getattr(job, "input_snapshot", None) or {}
    if not isinstance(snapshot, dict) or not snapshot.get("library_voice_audition"):
        return False
    item_id = str(snapshot.get("library_item_id") or "").strip()
    series_id = str(snapshot.get("series_id") or "").strip()
    if not item_id or not series_id:
        return False
    item = db.get(SeriesLibraryAsset, item_id)
    if item is None or item.series_id != series_id or item.asset_type != "character":
        return False
    if item.voice_mode != "design":
        return False
    snapshot_prompt = str(snapshot.get("voice_design_prompt") or "").strip()
    if snapshot_prompt and (item.voice_design_prompt or "").strip() != snapshot_prompt:
        return False
    snapshot_lang = str(snapshot.get("voice_language") or "").strip()
    if snapshot_lang and (item.voice_language or "").strip() != snapshot_lang:
        return False
    snapshot_seed = snapshot.get("voice_seed")
    if snapshot_seed is not None:
        if (item.voice_seed if item.voice_seed is not None else 42) != int(snapshot_seed):
            return False

    source: Path | None = None
    for asset in created_assets or []:
        if not isinstance(asset, dict) or asset.get("asset_type") != "audio":
            continue
        candidate = _abs_path(asset.get("file_path"))
        if (
            candidate is not None
            and candidate.exists()
            and candidate.is_file()
            and candidate.suffix.lower() in _VOICE_REF_SUFFIXES
        ):
            source = candidate
            break
    if source is None:
        return False

    target_dir = _voice_audition_dir(series_id, item_id)
    target_dir.mkdir(parents=True, exist_ok=True)
    target = target_dir / f"audition{source.suffix.lower()}"
    for old in target_dir.glob("audition.*"):
        if old != target:
            try:
                old.unlink()
            except OSError:
                pass
    shutil.copy2(source, target)
    item.voice_audition_path = _stored_rel(target)
    audition_text = str(snapshot.get("audition_text") or "").strip()
    if audition_text:
        item.voice_audition_text = audition_text[:500]
    return True


def _voice_generation_status(job: Job) -> str:
    raw = (job.status or "").strip().lower()
    if raw in {"queued", "chained_wait"}:
        return "queued"
    if raw == "running":
        return "running"
    if raw == "succeeded":
        return "succeeded"
    if raw in {"failed", "lost"}:
        return "failed"
    if raw in {"cancelled", "canceled"}:
        return "cancelled"
    return "queued"


def _voice_generation_matches_item(item: SeriesLibraryAsset, snapshot: dict[str, Any]) -> bool:
    """只有仍对应当前音色快照的任务才展示为处理状态，避免旧任务误导。"""
    if item.asset_type != "character" or item.voice_mode != "design":
        return False
    snap_prompt = str(snapshot.get("voice_design_prompt") or "").strip()
    if snap_prompt and (item.voice_design_prompt or "").strip() != snap_prompt:
        return False
    snap_language = str(snapshot.get("voice_language") or "").strip()
    if snap_language and (item.voice_language or "").strip() != snap_language:
        return False
    snap_seed = snapshot.get("voice_seed")
    if snap_seed is not None and item.voice_seed != snap_seed:
        return False
    return True


def _voice_generation_overview(
    db: Session,
    *,
    series_id: str,
    items: list[SeriesLibraryAsset],
) -> tuple[dict[str, dict[str, Any]], dict[str, Any] | None]:
    """按公共库条目汇总提示词音色试听任务状态，并给出最近一批一键生成的整体进度。"""
    rows = (
        db.query(Job)
        .filter(Job.job_type == "generate_audio", Job.input_snapshot.isnot(None))
        .order_by(Job.created_at.desc(), Job.id.desc())
        .all()
    )
    latest_by_item: dict[str, Job] = {}
    batches: dict[str, dict[str, Job]] = {}
    latest_batch_id: str | None = None
    for job in rows:
        snapshot = job.input_snapshot
        if not isinstance(snapshot, dict):
            continue
        if snapshot.get("series_id") != series_id:
            continue
        if not snapshot.get("library_voice_audition"):
            continue
        item_id = str(snapshot.get("library_item_id") or "")
        if not item_id:
            continue
        if item_id not in latest_by_item:
            latest_by_item[item_id] = job
        batch_id = str(snapshot.get("voice_match_batch_id") or "")
        if batch_id:
            if latest_batch_id is None:
                latest_batch_id = batch_id
            bucket = batches.setdefault(batch_id, {})
            if item_id not in bucket:
                bucket[item_id] = job

    generations: dict[str, dict[str, Any]] = {}
    for item in items:
        job = latest_by_item.get(item.id)
        if job is None:
            continue
        snapshot = job.input_snapshot if isinstance(job.input_snapshot, dict) else {}
        if not _voice_generation_matches_item(item, snapshot):
            continue
        status = _voice_generation_status(job)
        info: dict[str, Any] = {"status": status, "job_id": job.id}
        batch_id = str(snapshot.get("voice_match_batch_id") or "")
        if batch_id:
            info["batch_id"] = batch_id
        error = (job.error_msg or "").strip()
        if status in {"failed", "cancelled"} and error:
            info["error"] = error[:240]
        generations[item.id] = info

    batch_summary: dict[str, Any] | None = None
    if latest_batch_id:
        bucket = batches.get(latest_batch_id) or {}
        statuses = [_voice_generation_status(job) for job in bucket.values()]
        total = len(statuses)
        for job in bucket.values():
            snapshot = job.input_snapshot if isinstance(job.input_snapshot, dict) else {}
            try:
                total = max(total, int(snapshot.get("voice_match_batch_total") or 0))
            except (TypeError, ValueError):
                continue
        queued = statuses.count("queued")
        running = statuses.count("running")
        succeeded = statuses.count("succeeded")
        failed = statuses.count("failed") + statuses.count("cancelled")
        batch_summary = {
            "batch_id": latest_batch_id,
            "total": total,
            "done": succeeded + failed,
            "succeeded": succeeded,
            "failed": failed,
            "running": running,
            "queued": queued,
            "active": queued + running > 0,
        }
    return generations, batch_summary


def voice_match_batch_state(db: Session, series_id: str) -> dict[str, Any] | None:
    """最近一次一键生成音色批次的整体进度（供列表接口跨刷新恢复进度条）。"""
    _, batch = _voice_generation_overview(db, series_id=series_id, items=[])
    return batch


def _build_item_payload(
    item: SeriesLibraryAsset,
    source: Asset | None,
    voice_generation: dict[str, Any] | None = None,
) -> dict[str, Any]:
    stamp = _file_stamp(item)
    return {
        "id": item.id,
        "series_id": item.series_id,
        "asset_type": item.asset_type,
        "name": item.name,
        "file_path": item.file_path,
        "thumb_path": item.thumb_path,
        "file_url": f"/api/series/{item.series_id}/library/{item.id}/file?v={stamp}",
        "thumb_url": f"/api/series/{item.series_id}/library/{item.id}/file?thumb=true&v={stamp}",
        "voice": _voice_payload(item),
        "voice_generation": voice_generation,
        "source_episode_id": item.source_episode_id,
        "source_asset_id": item.source_asset_id,
        "source_asset": _source_payload(source),
        "created_at": item.created_at,
    }


def item_payload(db: Session, item: SeriesLibraryAsset) -> dict[str, Any]:
    """公共素材视图；附带源资产（存在时）供前端原位替换/重新生成。"""
    source = db.get(Asset, item.source_asset_id) if item.source_asset_id else None
    generations, _ = _voice_generation_overview(db, series_id=item.series_id, items=[item])
    return _build_item_payload(item, source, generations.get(item.id))


def items_payload(db: Session, items: list[SeriesLibraryAsset]) -> list[dict[str, Any]]:
    """批量组装列表，源资产一次查询取回，避免逐条 db.get 的 N+1。"""
    source_ids = {item.source_asset_id for item in items if item.source_asset_id}
    sources: dict[str, Asset] = {}
    if source_ids:
        rows = db.query(Asset).filter(Asset.id.in_(source_ids)).all()
        sources = {row.id: row for row in rows}
    generations: dict[str, dict[str, Any]] = {}
    if items:
        generations, _ = _voice_generation_overview(
            db, series_id=items[0].series_id, items=items
        )
    return [
        _build_item_payload(item, sources.get(item.source_asset_id), generations.get(item.id))
        for item in items
    ]


def _write_library_file(
    series_id: str, item_id: str, source: Path
) -> tuple[str, str | None]:
    """把图片复制成系列私有副本并生成缩略图，返回 (file_path, thumb_path)。"""
    target = (
        Path(get_settings().media_dir)
        / "series_library"
        / series_id
        / f"{item_id}{source.suffix or '.png'}"
    )
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(source, target)
    thumb_path: str | None = None
    try:
        from app.services.thumbnail import make_thumb

        thumb_path = _absolute_thumb(make_thumb(str(target), target.stem))
    except Exception:  # noqa: BLE001 - 缩略图失败不影响素材落盘
        thumb_path = None
    return _stored_rel(target), thumb_path


def _write_library_bytes(
    series_id: str, item_id: str, data: bytes, suffix: str
) -> tuple[str, str | None]:
    """上传替换：直接覆盖公共素材的图片副本（不追溯已引入的集）。"""
    target = (
        Path(get_settings().media_dir)
        / "series_library"
        / series_id
        / f"{item_id}{suffix or '.png'}"
    )
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(data)
    thumb_path: str | None = None
    try:
        from app.services.thumbnail import make_thumb

        thumb_path = _absolute_thumb(make_thumb(str(target), target.stem))
    except Exception:  # noqa: BLE001 - 缩略图失败不影响替换
        thumb_path = None
    return _stored_rel(target), thumb_path


def _episode_for_project(
    db: Session, project_id: str | None, series_id: str
) -> SeriesEpisode | None:
    if not project_id:
        return None
    return (
        db.query(SeriesEpisode)
        .filter(
            SeriesEpisode.series_id == series_id,
            SeriesEpisode.project_id == project_id,
        )
        .first()
    )


def _approved_voice_snapshot(
    db: Session, *, series_id: str, item_id: str, project_id: str, character_id: str
) -> dict[str, Any]:
    """取角色已确认的默认音色快照（预设 / 参考音频克隆 / 提示词生成）。"""
    from app.services.tts_params import (
        VOICE_MODE_CLONE,
        VOICE_MODE_DESIGN,
        normalize_tts_lang,
        normalize_voice_mode,
    )

    rows = (
        db.query(VoiceProfile)
        .filter(
            VoiceProfile.project_id == project_id,
            VoiceProfile.character_id == character_id,
        )
        .order_by(VoiceProfile.is_default.desc(), VoiceProfile.updated_at.desc())
        .all()
    )
    for vp in rows:
        if not (vp.approved and vp.enabled):
            continue
        mode = normalize_voice_mode(vp.mode)
        if mode == VOICE_MODE_CLONE:
            asset = db.get(Asset, vp.voice_reference_asset_id or "")
            source = _abs_path(asset.file_path) if asset is not None else None
            if source is None or not source.exists():
                continue
            try:
                ref_path, duration_ms = _store_reference_file(
                    series_id, item_id, source
                )
            except HTTPException:
                continue
            return {
                "voice_mode": "clone",
                "voice_library_id": None,
                "voice_id": vp.voice_id or f"clone_{item_id[-12:]}",
                "voice_name": vp.voice_name or "克隆音色",
                "voice_language": normalize_tts_lang(vp.language),
                "voice_seed": vp.voice_seed,
                "voice_reference_path": ref_path,
                "voice_reference_text": vp.voice_reference_text,
                "voice_reference_duration_ms": duration_ms,
            }
        if mode == VOICE_MODE_DESIGN:
            prompt = (vp.default_instruct or "").strip()
            if not prompt:
                continue
            return {
                "voice_mode": "design",
                "voice_library_id": None,
                "voice_id": vp.voice_id or f"design_{item_id[-12:]}",
                "voice_name": vp.voice_name or "提示词音色",
                "voice_language": normalize_tts_lang(vp.language),
                "voice_design_prompt": prompt,
                "voice_seed": vp.voice_seed if vp.voice_seed is not None else 42,
            }
        if vp.voice_id and vp.voice_library_id:
            return {
                "voice_mode": "preset",
                "voice_library_id": vp.voice_library_id,
                "voice_id": vp.voice_id,
                "voice_name": vp.voice_name or vp.voice_id,
                "voice_language": normalize_tts_lang(vp.language),
            }
    return {}


def _character_for_asset(db: Session, asset: Asset) -> Character | None:
    if asset.asset_type != "character":
        return None
    if asset.entity_type == "character" and asset.entity_id:
        ent = db.get(Character, asset.entity_id)
        if ent is not None and ent.project_id == asset.project_id:
            return ent
    row = (
        db.query(Character)
        .filter(
            Character.project_id == asset.project_id,
            Character.portrait_asset_id == asset.id,
        )
        .first()
    )
    if row is not None:
        return row
    return (
        db.query(Character)
        .filter(Character.project_id == asset.project_id, Character.name == asset.name)
        .first()
    )


def _copy_voice_reference_into_project(
    db: Session, *, project_id: str, item: SeriesLibraryAsset, name: str
) -> Asset | None:
    source = _voice_reference_file(item)
    if source is None:
        return None
    version = _next_asset_version(db, project_id, "audio", name)
    asset_id = ids.asset_id()
    target = (
        Path(get_settings().media_dir)
        / "series_library_voice_imports"
        / project_id
        / f"{item.id}_{asset_id}_v{version}{source.suffix or '.wav'}"
    )
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(source, target)
    row = Asset(
        id=asset_id,
        project_id=project_id,
        asset_type="audio",
        name=name[:200],
        version=version,
        file_path=_stored_rel(target),
        thumb_path=None,
        validity="current",
        review_status=None,
        input_snapshot={
            "source": "series_library_voice_reference",
            "source_series_library_asset_id": item.id,
            "source_series_library_name": item.name,
            "source_voice_reference_path": item.voice_reference_path,
            "imported_at": _now().isoformat(),
        },
        updated_at=_now(),
    )
    db.add(row)
    db.flush()
    return row


def _reusable_voice_reference_asset(
    db: Session, *, item: SeriesLibraryAsset, current: VoiceProfile | None
) -> Asset | None:
    if current is None or current.mode != "voice_clone":
        return None
    if not current.voice_reference_asset_id:
        return None
    asset = db.get(Asset, current.voice_reference_asset_id)
    if asset is None:
        return None
    snapshot = asset.input_snapshot if isinstance(asset.input_snapshot, dict) else {}
    if snapshot.get("source_series_library_asset_id") != item.id:
        return None
    if snapshot.get("source_voice_reference_path") != item.voice_reference_path:
        return None
    path = _abs_path(asset.file_path)
    if path is None or not path.exists():
        return None
    return asset


def _apply_library_voice_to_profile(
    db: Session,
    *,
    item: SeriesLibraryAsset,
    character: Character,
    current: VoiceProfile | None = None,
    match_reason: str = "同步自系列公共资产库",
) -> VoiceProfile | None:
    """把公共库角色音色写入单集角色 VoiceProfile（不改变已有 profile id）。"""
    source = _voice_source(item)
    if source is None:
        return None
    fields: dict[str, Any] = {
        "project_id": character.project_id,
        "character_id": character.id,
        "voice_provider": "qwen3_tts",
        "voice_name": item.voice_name or item.voice_id or "自定义音色",
        "language": item.voice_language or "Chinese",
        "speed": 1.0,
        "pitch": None,
        "default_emotion": "neutral",
        "default_instruct": "",
        "voice_library_id": None,
        "voice_reference_asset_id": None,
        "voice_reference_text": None,
        "voice_seed": None,
        "approved": True,
        "enabled": True,
        "is_default": True,
        "is_locked": False,
        "source": "inherited",
        "match_reason": match_reason,
        "match_score": None,
        "alternatives": None,
        "voice_profile_json": None,
        "preview_asset_id": None,
        "preview_text": None,
        "preview_signature": None,
    }
    if source == "preset":
        if not item.voice_library_id or not item.voice_id:
            return None
        fields.update(
            mode="custom_voice",
            voice_model="Qwen/Qwen3-TTS-12Hz-1.7B-CustomVoice",
            voice_id=item.voice_id,
            voice_library_id=item.voice_library_id,
        )
    elif source == "clone":
        asset = _reusable_voice_reference_asset(db, item=item, current=current)
        if asset is None:
            asset = _copy_voice_reference_into_project(
                db,
                project_id=character.project_id,
                item=item,
                name=f"{item.voice_name or item.name}参考音频",
            )
        if asset is None:
            return None
        fields.update(
            mode="voice_clone",
            voice_model="Qwen/Qwen3-TTS-12Hz-1.7B-Base",
            voice_id=item.voice_id or f"clone_{item.id[-12:]}",
            voice_reference_asset_id=asset.id,
            voice_reference_text=item.voice_reference_text,
            voice_seed=item.voice_seed,
        )
    else:
        prompt = (item.voice_design_prompt or "").strip()
        if not prompt:
            return None
        fields.update(
            mode="voice_design",
            voice_model="Qwen/Qwen3-TTS-12Hz-1.7B-VoiceDesign",
            voice_id=item.voice_id or f"design_{item.id[-12:]}",
            default_instruct=prompt,
            voice_seed=item.voice_seed if item.voice_seed is not None else 42,
        )
    if current is None:
        profile = VoiceProfile(
            id=ids.voice_profile_id(),
            created_at=_now(),
            updated_at=_now(),
            **fields,
        )
        db.add(profile)
    else:
        for key, value in fields.items():
            setattr(current, key, value)
        current.updated_at = _now()
        profile = current
    db.flush()
    return profile


def _inherit_library_voice(
    db: Session, *, project_id: str, entity: Any, item: SeriesLibraryAsset
) -> bool:
    """新集引入角色时继承公共库音色：仅当本集角色尚无任何 VoiceProfile 时创建。"""
    source = _voice_source(item)
    if item.asset_type != "character" or source is None:
        return False
    exists = (
        db.query(VoiceProfile.id)
        .filter(
            VoiceProfile.project_id == project_id,
            VoiceProfile.character_id == entity.id,
        )
        .first()
    )
    if exists is not None:
        return False
    profile = _apply_library_voice_to_profile(
        db,
        item=item,
        character=entity,
        match_reason="继承自系列公共资产库",
    )
    return profile is not None


def library_voice_available(item: SeriesLibraryAsset) -> bool:
    """公共库角色是否已有可直接沿用的音色（克隆需参考音频文件仍在）。"""
    source = _voice_source(item)
    if source is None:
        return False
    if source == "preset":
        return bool(item.voice_library_id and item.voice_id)
    if source == "clone":
        return _voice_reference_file(item) is not None
    return bool((item.voice_design_prompt or "").strip())


def find_library_character_item(
    db: Session, *, series_id: str, character: Character
) -> SeriesLibraryAsset | None:
    """找到单集角色对应的系列公共库角色条目（优先肖像来源，其次名称/别名匹配）。"""
    if character.portrait_asset_id:
        asset = db.get(Asset, character.portrait_asset_id)
        snapshot = (
            asset.input_snapshot
            if asset is not None and isinstance(asset.input_snapshot, dict)
            else {}
        )
        source_item_id = snapshot.get("source_series_library_asset_id")
        if source_item_id:
            item = db.get(SeriesLibraryAsset, source_item_id)
            if (
                item is not None
                and item.series_id == series_id
                and item.asset_type == "character"
            ):
                return item
            return None
    candidates = _entity_candidate_names(db, series_id, "character", character.name or "")
    return _find_library_item_by_names(
        db, series_id=series_id, asset_type="character", candidate_names=candidates
    )


def inherit_library_voice_to_character(
    db: Session,
    *,
    item: SeriesLibraryAsset,
    character: Character,
    match_reason: str = "沿用系列公共资产库音色",
) -> VoiceProfile | None:
    """把公共库角色已有音色直接写入单集角色（新建或覆盖当前默认配置）。"""
    return _apply_library_voice_to_profile(
        db, item=item, character=character, match_reason=match_reason
    )


def apply_library_design_snapshot(
    item: SeriesLibraryAsset,
    *,
    voice_name: str,
    design_prompt: str,
    language: str,
    seed: int,
    audition_text: str | None = None,
) -> None:
    """把新生成的提示词音色写回公共库角色条目（不触发跨集同步）。"""
    _delete_item_voice_reference(item)
    _clear_item_voice_audition(item)
    item.voice_mode = "design"
    item.voice_library_id = None
    item.voice_id = f"design_{item.id[-12:]}"
    item.voice_name = voice_name
    item.voice_language = language
    item.voice_design_prompt = design_prompt
    item.voice_seed = seed
    item.voice_reference_path = None
    item.voice_reference_text = None
    item.voice_reference_duration_ms = None
    item.voice_audition_text = (audition_text or "").strip() or None


def _reusable_voice_audition_asset(
    db: Session, *, item: SeriesLibraryAsset, profile: VoiceProfile
) -> Asset | None:
    if not profile.preview_asset_id:
        return None
    asset = db.get(Asset, profile.preview_asset_id)
    if asset is None:
        return None
    snapshot = asset.input_snapshot if isinstance(asset.input_snapshot, dict) else {}
    if snapshot.get("source_series_library_asset_id") != item.id:
        return None
    if snapshot.get("source_voice_audition_path") != item.voice_audition_path:
        return None
    path = _abs_path(asset.file_path)
    if path is None or not path.exists():
        return None
    return asset


def _copy_voice_audition_into_project(
    db: Session, *, project_id: str, item: SeriesLibraryAsset, name: str
) -> Asset | None:
    source = _voice_audition_file(item)
    if source is None:
        return None
    version = _next_asset_version(db, project_id, "audio", name)
    asset_id = ids.asset_id()
    target = (
        Path(get_settings().media_dir)
        / "series_library_voice_imports"
        / project_id
        / f"{item.id}_{asset_id}_v{version}{source.suffix or '.mp3'}"
    )
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(source, target)
    row = Asset(
        id=asset_id,
        project_id=project_id,
        asset_type="audio",
        name=name[:200],
        version=version,
        file_path=_stored_rel(target),
        thumb_path=None,
        validity="current",
        review_status=None,
        input_snapshot={
            "source": "series_library_voice_audition",
            "source_series_library_asset_id": item.id,
            "source_series_library_name": item.name,
            "source_voice_audition_path": item.voice_audition_path,
            "imported_at": _now().isoformat(),
        },
        updated_at=_now(),
    )
    db.add(row)
    db.flush()
    return row


def apply_library_audition_preview(
    db: Session,
    *,
    item: SeriesLibraryAsset,
    profile: VoiceProfile,
    preview_text: str | None = None,
) -> bool:
    """公共库已有试听音频时复制成本集资产并写入试听缓存指纹，打开抽屉可直接播放。"""
    from app.services import tts_params

    if _voice_audition_file(item) is None:
        return False
    text = (preview_text or "你好，这是音色试听。").strip() or "你好，这是音色试听。"
    asset = _reusable_voice_audition_asset(db, item=item, profile=profile)
    if asset is None:
        asset = _copy_voice_audition_into_project(
            db, project_id=profile.project_id, item=item, name=f"{item.name}试听音频"
        )
    if asset is None:
        return False
    profile.preview_asset_id = asset.id
    profile.preview_text = text
    profile.preview_signature = tts_params.preview_signature(profile, text)
    profile.updated_at = _now()
    db.flush()
    return True


def _matching_episode_characters(
    db: Session, item: SeriesLibraryAsset
) -> list[Character]:
    """找到本系列各集中与公共库角色对应的单集角色。"""
    rows = (
        db.query(SeriesEpisode.project_id)
        .filter(
            SeriesEpisode.series_id == item.series_id,
            SeriesEpisode.project_id.isnot(None),
        )
        .all()
    )
    project_ids = {row[0] for row in rows if row[0]}
    if not project_ids:
        return []
    characters = (
        db.query(Character)
        .filter(Character.project_id.in_(project_ids))
        .order_by(Character.created_at.asc(), Character.id.asc())
        .all()
    )
    portrait_ids = {c.portrait_asset_id for c in characters if c.portrait_asset_id}
    assets: dict[str, Asset] = {}
    if portrait_ids:
        assets = {
            asset.id: asset
            for asset in db.query(Asset).filter(Asset.id.in_(portrait_ids)).all()
        }
    matched: list[Character] = []
    for character in characters:
        asset = assets.get(character.portrait_asset_id) if character.portrait_asset_id else None
        snapshot = asset.input_snapshot if asset is not None and isinstance(asset.input_snapshot, dict) else {}
        source_item_id = snapshot.get("source_series_library_asset_id")
        if source_item_id == item.id:
            matched.append(character)
            continue
        if source_item_id:
            continue
        candidates = _entity_candidate_names(
            db, item.series_id, "character", character.name or ""
        )
        found = _find_library_item_by_names(
            db,
            series_id=item.series_id,
            asset_type="character",
            candidate_names=candidates,
        )
        if found is not None and found.id == item.id:
            matched.append(character)
    return matched


def _sync_library_voice_to_episodes(
    db: Session, item: SeriesLibraryAsset, *, skip_project_id: str | None = None
) -> int:
    """把公共库音色同步到本系列各集同名角色（已有默认音色会被覆盖）。"""
    if item.asset_type != "character" or _voice_source(item) is None:
        return 0
    synced = 0
    for character in _matching_episode_characters(db, item):
        if skip_project_id and character.project_id == skip_project_id:
            continue
        profiles = (
            db.query(VoiceProfile)
            .filter(
                VoiceProfile.project_id == character.project_id,
                VoiceProfile.character_id == character.id,
            )
            .order_by(
                VoiceProfile.is_default.desc(),
                VoiceProfile.created_at.asc(),
                VoiceProfile.id.asc(),
            )
            .all()
        )
        current = next((p for p in profiles if p.is_default), None)
        if current is None and profiles:
            current = profiles[0]
        profile = _apply_library_voice_to_profile(
            db, item=item, character=character, current=current
        )
        if profile is None:
            continue
        for other in profiles:
            if other is not profile and other.is_default:
                other.is_default = False
        waiting = (
            db.query(AudioSegment)
            .filter(
                AudioSegment.project_id == character.project_id,
                AudioSegment.character_id == character.id,
                AudioSegment.track_type == "dialogue",
                AudioSegment.generation_status == "waiting_voice_confirmation",
            )
            .all()
        )
        for segment in waiting:
            segment.generation_status = "pending"
        synced += 1
    db.flush()
    return synced


def _clear_library_voice_from_episodes(db: Session, item: SeriesLibraryAsset) -> int:
    """公共库清空音色时，移除本系列各集自动同步且未被音频引用的音色配置。"""
    if item.asset_type != "character":
        return 0
    removed = 0
    for character in _matching_episode_characters(db, item):
        profiles = (
            db.query(VoiceProfile)
            .filter(
                VoiceProfile.project_id == character.project_id,
                VoiceProfile.character_id == character.id,
            )
            .all()
        )
        for profile in profiles:
            if profile.source != "inherited":
                continue
            referenced = (
                db.query(AudioSegment.id)
                .filter(AudioSegment.voice_profile_id == profile.id)
                .first()
            )
            if referenced is not None:
                continue
            db.delete(profile)
            removed += 1
    db.flush()
    return removed


def set_item_voice(
    db: Session,
    *,
    series_id: str,
    item_id: str,
    voice_library_id: str | None = None,
    mode: str | None = None,
    voice_name: str | None = None,
    language: str | None = None,
    design_prompt: str | None = None,
    seed: int | None = None,
    reference_audio_token: str | None = None,
    reference_text: str | None = None,
) -> SeriesLibraryAsset:
    """设置/清除系列公共角色的音色快照；支持系统预设、参考音频克隆、提示词生成。"""
    from app.services.tts_params import normalize_tts_lang

    item = get_item(db, series_id, item_id)
    if item.asset_type != "character":
        raise errors.invalid_request("只有角色公共素材可以设置音色")

    key = (voice_library_id or "").strip()
    effective = (mode or "").strip().lower()
    if not effective:
        effective = "preset" if key else None

    if effective is None or (effective == "preset" and not key):
        _clear_item_voice(item)
        _clear_library_voice_from_episodes(db, item)
        db.commit()
        db.refresh(item)
        return item

    if effective == "preset":
        voice = db.get(VoiceLibrary, key)
        if voice is None:
            voice = (
                db.query(VoiceLibrary).filter(VoiceLibrary.voice_code == key).first()
            )
        if voice is None:
            raise errors.biz_error(
                code="voice_library_not_found", http=404, message="系统音色不存在"
            )
        if not voice.enabled:
            raise errors.invalid_request("该音色已停用，不能选择")
        _delete_item_voice_reference(item)
        _clear_item_voice_audition(item)
        item.voice_mode = "preset"
        item.voice_library_id = voice.id
        item.voice_id = voice.speaker_id
        item.voice_name = voice.name
        item.voice_language = normalize_tts_lang(voice.language)
        item.voice_design_prompt = None
        item.voice_seed = None
        item.voice_reference_path = None
        item.voice_reference_text = None
        item.voice_reference_duration_ms = None
    elif effective == "design":
        prompt = (design_prompt or "").strip()
        if not prompt:
            raise errors.invalid_request("请填写音色描述（提示词）")
        if len(prompt) > 500:
            raise errors.invalid_request("音色描述不能超过 500 字")
        _delete_item_voice_reference(item)
        next_lang = normalize_tts_lang(language)
        next_seed = int(seed) if seed is not None else 42
        same_design = (
            item.voice_mode == "design"
            and (item.voice_design_prompt or "").strip() == prompt
            and normalize_tts_lang(item.voice_language) == next_lang
            and (item.voice_seed if item.voice_seed is not None else 42) == next_seed
        )
        if not same_design:
            _clear_item_voice_audition(item)
        item.voice_mode = "design"
        item.voice_library_id = None
        item.voice_id = f"design_{item.id[-12:]}"
        item.voice_name = (voice_name or "").strip()[:100] or "提示词音色"
        item.voice_language = next_lang
        item.voice_design_prompt = prompt
        item.voice_seed = next_seed
        item.voice_reference_path = None
        item.voice_reference_text = None
        item.voice_reference_duration_ms = None
    elif effective == "clone":
        token = (reference_audio_token or "").strip()
        new_ref_path: str | None = None
        new_duration: int | None = None
        if token:
            draft = _draft_file_path(series_id, item_id, token)
            if draft is None or not draft.exists():
                raise errors.invalid_request("参考音频草稿不存在，请重新上传")
            new_ref_path, new_duration = _store_reference_file(
                series_id, item_id, draft, move=True
            )
        elif not (item.voice_mode == "clone" and _voice_reference_file(item) is not None):
            raise errors.invalid_request("请先上传参考音频")
        else:
            new_ref_path = item.voice_reference_path
            new_duration = item.voice_reference_duration_ms
        _clear_item_voice_audition(item)
        item.voice_mode = "clone"
        item.voice_library_id = None
        item.voice_id = f"clone_{item.id[-12:]}"
        item.voice_name = (
            (voice_name or "").strip()[:100] or "克隆音色"
        )
        item.voice_language = normalize_tts_lang(language)
        item.voice_design_prompt = None
        item.voice_seed = int(seed) if seed is not None else None
        item.voice_reference_path = new_ref_path
        item.voice_reference_text = (reference_text or "").strip() or None
        item.voice_reference_duration_ms = new_duration
    else:
        raise errors.invalid_request("不支持的音色来源")

    _sync_library_voice_to_episodes(db, item)
    db.commit()
    db.refresh(item)
    return item


def preview_library_voice(
    db: Session,
    *,
    series_id: str,
    item_id: str,
    mode: str,
    text: str | None = None,
    language: str | None = None,
    design_prompt: str | None = None,
    seed: int | None = None,
    reference_audio_token: str | None = None,
    reference_text: str | None = None,
) -> dict[str, Any]:
    """公共库角色音色试听：克隆用草稿/已存参考音频，提示词生成直接走 VoiceDesign。"""
    from app.models import Job
    from app.services import tts_workflow as tts_wf_service
    from app.services.tts_params import normalize_tts_lang

    item = get_item(db, series_id, item_id)
    if item.asset_type != "character":
        raise errors.invalid_request("只有角色公共素材可以试听音色")
    source = (mode or "").strip().lower()
    if source not in ("clone", "design"):
        raise errors.invalid_request("仅支持试听克隆或提示词生成音色")

    preview_text = (text or "").strip()[:500] or "这是一段音色试听，请听听效果。"
    lang = normalize_tts_lang(language or item.voice_language)
    save_audition = False

    if source == "clone":
        token = (reference_audio_token or "").strip()
        ref_path: Path | None = None
        if token:
            ref_path = _draft_file_path(series_id, item_id, token)
            if ref_path is None or not ref_path.exists():
                raise errors.invalid_request("参考音频草稿不存在，请重新上传")
        elif item.voice_mode == "clone":
            ref_path = _voice_reference_file(item)
        if ref_path is None:
            raise errors.invalid_request("请先上传参考音频")
        wf = tts_wf_service.resolve_clone_workflow(db)
        if wf is None:
            raise errors.biz_error(
                code="voice_clone_workflow_missing",
                http=422,
                message="当前没有可用的参考音频克隆工作流，请先在设置中导入",
            )
        params: dict[str, Any] = {
            "tts_text": preview_text,
            "tts_lang": lang,
            "__media__": {"tts_voice_ref": str(ref_path)},
        }
        ref_text_value = (
            reference_text if reference_text is not None else (item.voice_reference_text or "")
        )
        if ref_text_value.strip():
            params["tts_ref_text"] = ref_text_value.strip()
        if seed is not None:
            params["seed"] = int(seed)
    else:
        prompt = (design_prompt or "").strip()
        if not prompt:
            raise errors.invalid_request("请填写音色描述（提示词）")
        if len(prompt) > 500:
            raise errors.invalid_request("音色描述不能超过 500 字")
        if not (text or "").strip() and (item.voice_audition_text or "").strip():
            preview_text = (item.voice_audition_text or "").strip()[:500]
        wf = tts_wf_service.resolve_design_workflow(db)
        if wf is None:
            raise errors.biz_error(
                code="voice_design_workflow_missing",
                http=422,
                message="当前没有可用的提示词生成音色工作流，请先在设置中导入",
            )
        requested_seed = int(seed) if seed is not None else 42
        save_audition = (
            item.voice_mode == "design"
            and (item.voice_design_prompt or "").strip() == prompt
            and normalize_tts_lang(item.voice_language) == lang
            and (item.voice_seed if item.voice_seed is not None else 42) == requested_seed
        )
        params = {
            "tts_text": preview_text,
            "tts_design_prompt": prompt,
            "tts_lang": lang,
            "seed": requested_seed,
        }

    episode = (
        db.query(SeriesEpisode)
        .filter(
            SeriesEpisode.series_id == series_id,
            SeriesEpisode.project_id.isnot(None),
        )
        .order_by(SeriesEpisode.created_at.asc())
        .first()
    )
    project_id = episode.project_id if episode is not None else None
    if project_id is None:
        project = (
            db.query(Project)
            .filter(Project.deleted_at.is_(None))
            .order_by(Project.created_at.asc())
            .first()
        )
        project_id = project.id if project is not None else None
    if project_id is None:
        raise errors.biz_error(
            code="no_project_for_voice_preview",
            http=422,
            message="请先创建项目后再试听音色",
        )

    snapshot: dict[str, Any] = {
        "library_voice_preview": True,
        "series_id": series_id,
        "library_item_id": item_id,
        "voice_source": source,
        "preview_text": preview_text,
    }
    if save_audition:
        snapshot.update(
            {
                "library_voice_audition": True,
                "voice_design_prompt": prompt,
                "voice_language": lang,
                "voice_seed": requested_seed,
                "audition_text": preview_text,
            }
        )
    job = Job(
        id=ids.job_id(),
        project_id=project_id,
        shot_id=None,
        job_type="generate_audio",
        status="queued",
        workflow_id=wf.id,
        params=params,
        input_snapshot=snapshot,
        priority=50,
        created_at=datetime.now(),
    )
    db.add(job)
    db.commit()
    return {"job_id": job.id, "status": job.status, "mode": source, "workflow_id": wf.id}


def _find_character_in_projects(
    db: Session, project_ids: list[str], item: SeriesLibraryAsset
) -> Character | None:
    if not project_ids:
        return None
    norm = item.normalized_name or normalize_name(item.name)
    return (
        db.query(Character)
        .filter(
            Character.project_id.in_(project_ids),
            (Character.name == item.name) | (Character.normalized_name == norm),
        )
        .order_by(Character.name.asc())
        .first()
    )


def _voice_match_context_for_item(db: Session, item: SeriesLibraryAsset) -> SimpleNamespace:
    """为公共库角色拼出声音画像所需的上下文（来源集角色 > 系列其他集角色 > 系列实体表）。"""
    def ctx(description: str = "", traits: str = "") -> SimpleNamespace:
        return SimpleNamespace(
            id=item.id, name=item.name, description=description, traits=traits
        )

    if item.source_asset_id:
        asset = db.get(Asset, item.source_asset_id)
        if asset is not None:
            ch = _character_for_asset(db, asset)
            if ch is not None:
                return ctx(ch.description or ch.appearance or "", ch.traits or "")

    if item.source_episode_id:
        episode = db.get(SeriesEpisode, item.source_episode_id)
        if episode is not None and episode.project_id:
            ch = _find_character_in_projects(db, [episode.project_id], item)
            if ch is not None:
                return ctx(ch.description or ch.appearance or "", ch.traits or "")

    project_ids = [
        pid
        for (pid,) in db.query(SeriesEpisode.project_id)
        .filter(
            SeriesEpisode.series_id == item.series_id,
            SeriesEpisode.project_id.isnot(None),
        )
        .all()
    ]
    ch = _find_character_in_projects(db, project_ids, item)
    if ch is not None:
        return ctx(ch.description or ch.appearance or "", ch.traits or "")

    series_rows = (
        db.query(SeriesAsset)
        .filter(
            SeriesAsset.series_id == item.series_id,
            SeriesAsset.asset_type == "character",
            SeriesAsset.lifecycle_status == "active",
        )
        .all()
    )
    target_name = item.normalized_name or normalize_name(item.name)
    for row in series_rows:
        names = {normalize_name(row.canonical_name)}
        names.update(normalize_name(alias) for alias in (row.aliases or []))
        if target_name in names:
            return ctx(row.description or row.appearance or "")
    return ctx()


def _preview_project_id(db: Session, series_id: str) -> str | None:
    episode = (
        db.query(SeriesEpisode)
        .filter(
            SeriesEpisode.series_id == series_id,
            SeriesEpisode.project_id.isnot(None),
        )
        .order_by(SeriesEpisode.created_at.asc())
        .first()
    )
    if episode is not None:
        return episode.project_id
    project = (
        db.query(Project)
        .filter(Project.deleted_at.is_(None))
        .order_by(Project.created_at.asc())
        .first()
    )
    return project.id if project is not None else None


def _series_voice_language(series: Series) -> str:
    from app.services.tts_params import normalize_tts_lang

    raw = (series.language or "").strip()
    low = raw.lower()
    if low.startswith("zh") or low in {"cn", "chinese", "中文", "普通话"}:
        return "Chinese"
    if low.startswith("en") or low in {"english", "英文", "英语"}:
        return "English"
    return normalize_tts_lang(raw) or "Chinese"


def match_library_voices(
    db: Session,
    *,
    series_id: str,
    item_ids: list[str] | None = None,
) -> dict[str, Any]:
    """一键自动生成公共库角色音色：LLM 生成提示词音色快照，再入队试听音频任务。

    - 已设置音色（预设/克隆/提示词生成）的角色跳过，不覆盖人工选择。
    - LLM 未配置/失败、缺少提示词生成工作流或无可用项目时整次请求报 422，不落库、不入队。
    """
    from app.models import Job
    from app.services import tts_workflow as tts_wf_service
    from app.services.series import library_voice_design

    items = list_items(db, series_id, asset_type="character")
    if item_ids:
        wanted = set(item_ids)
        items = [item for item in items if item.id in wanted]
    if not items:
        return {"matched": [], "skipped": [], "jobs": {}, "total": 0, "batch_id": None}

    pending: list[SeriesLibraryAsset] = []
    skipped: list[dict[str, Any]] = []
    for item in items:
        source = _voice_source(item)
        if source is not None:
            skipped.append(
                {
                    "item_id": item.id,
                    "name": item.name,
                    "reason": f"已设置音色（{_VOICE_SOURCE_LABELS.get(source, source)}）",
                }
            )
            continue
        pending.append(item)
    if not pending:
        return {"matched": [], "skipped": skipped, "jobs": {}, "total": 0, "batch_id": None}

    wf = tts_wf_service.resolve_design_workflow(db)
    if wf is None:
        raise errors.biz_error(
            code="voice_design_workflow_missing",
            http=422,
            message="当前没有可用的提示词生成音色工作流，请先在设置中导入",
        )
    project_id = _preview_project_id(db, series_id)
    if project_id is None:
        raise errors.biz_error(
            code="no_project_for_voice_design",
            http=422,
            message="请先创建项目后再自动生成音色",
        )

    series = db.get(Series, series_id)
    if series is None:
        raise errors.series_not_found()
    language = _series_voice_language(series)
    contexts = [_voice_match_context_for_item(db, item) for item in pending]
    designs = library_voice_design.generate_library_voice_designs(
        series_name=series.name or "",
        genre=series.genre,
        style=series.style,
        language=language,
        characters=[
            {
                "item_id": c.id,
                "name": c.name,
                "description": (c.description or "")[:2000],
                "traits": (c.traits or "")[:1000],
            }
            for c in contexts
        ],
    )

    seed = library_voice_design.DEFAULT_VOICE_SEED
    batch_id = f"vmb_{uuid.uuid4().hex[:12]}"
    matched: list[dict[str, Any]] = []
    jobs: dict[str, str] = {}
    for item in pending:
        design = designs[item.id]
        _clear_item_voice_audition(item)
        item.voice_mode = "design"
        item.voice_library_id = None
        item.voice_id = f"design_{item.id[-12:]}"
        item.voice_name = design["voice_name"]
        item.voice_language = language
        item.voice_design_prompt = design["design_prompt"]
        item.voice_seed = seed
        item.voice_reference_path = None
        item.voice_reference_text = None
        item.voice_reference_duration_ms = None
        item.voice_audition_text = design["audition_text"]
        _sync_library_voice_to_episodes(db, item)
        job = Job(
            id=ids.job_id(),
            project_id=project_id,
            shot_id=None,
            job_type="generate_audio",
            status="queued",
            workflow_id=wf.id,
            params={
                "tts_text": design["audition_text"],
                "tts_design_prompt": design["design_prompt"],
                "tts_lang": language,
                "seed": seed,
            },
            input_snapshot={
                "library_voice_audition": True,
                "series_id": series_id,
                "library_item_id": item.id,
                "voice_source": "design",
                "voice_design_prompt": design["design_prompt"],
                "voice_language": language,
                "voice_seed": seed,
                "audition_text": design["audition_text"],
                "voice_match_batch_id": batch_id,
                "voice_match_batch_total": len(pending),
            },
            priority=50,
            created_at=datetime.now(),
        )
        db.add(job)
        jobs[item.id] = job.id
        matched.append(
            {
                "item_id": item.id,
                "name": item.name,
                "voice_mode": "design",
                "voice_id": item.voice_id,
                "voice_name": item.voice_name,
                "language": item.voice_language,
                "design_prompt": item.voice_design_prompt,
                "seed": seed,
                "audition_text": item.voice_audition_text,
                "job_id": job.id,
            }
        )
    db.commit()
    return {
        "matched": matched,
        "skipped": skipped,
        "jobs": jobs,
        "total": len(matched),
        "batch_id": batch_id,
    }


def promote_asset(
    db: Session,
    *,
    series: Series,
    asset_id: str,
    name: str | None = None,
) -> SeriesLibraryAsset:
    """把本系列某集项目里的资产收录为公共素材（复制一份图片，不引用原行）。"""
    asset = db.get(Asset, asset_id)
    if asset is None:
        raise errors.biz_error(code="asset_not_found", http=404, message="资产不存在")
    if asset.asset_type not in SERIES_LIBRARY_ASSET_TYPES:
        raise errors.invalid_request(
            f"只有 {SERIES_LIBRARY_ASSET_TYPES} 可作为公共素材收录"
        )
    episode = _episode_for_project(db, asset.project_id, series.id)
    if episode is None:
        raise errors.invalid_request("该资产不属于本连续集的剧集项目，无法收录")

    source = _abs_path(asset.file_path)
    if source is None or not source.exists():
        raise errors.invalid_request("该资产还没有图片文件，无法收录")

    display_name = (name or asset.name or "").strip()[:200]
    normalized = normalize_name(display_name)
    if not normalized:
        raise errors.invalid_request("公共素材必须有名称")

    existing = (
        db.query(SeriesLibraryAsset)
        .filter(
            SeriesLibraryAsset.series_id == series.id,
            SeriesLibraryAsset.asset_type == asset.asset_type,
            SeriesLibraryAsset.normalized_name == normalized,
        )
        .first()
    )
    if existing is not None:
        raise errors.biz_error(
            code="series_library_name_conflict",
            http=409,
            message=(
                f"公共素材库已有同名{_TYPE_LABEL.get(asset.asset_type, '资产')}"
                f"「{existing.name}」，请改名后再收录"
            ),
        )

    item_id = ids.series_library_asset_id()
    file_path, thumb_path = _write_library_file(series.id, item_id, source)

    voice_fields: dict[str, Any] = {}
    if asset.asset_type == "character":
        character = _character_for_asset(db, asset)
        if character is not None:
            voice_fields = _approved_voice_snapshot(
                db,
                series_id=series.id,
                item_id=item_id,
                project_id=asset.project_id,
                character_id=character.id,
            )

    row = SeriesLibraryAsset(
        id=item_id,
        series_id=series.id,
        asset_type=asset.asset_type,
        name=display_name,
        normalized_name=normalized,
        file_path=file_path,
        thumb_path=thumb_path,
        source_episode_id=episode.id,
        source_asset_id=asset.id,
        created_at=_now(),
        **voice_fields,
    )
    db.add(row)
    db.flush()
    if voice_fields:
        _sync_library_voice_to_episodes(db, row, skip_project_id=asset.project_id)
    db.commit()
    db.refresh(row)
    return row


def list_items(
    db: Session,
    series_id: str,
    *,
    asset_type: str | None = None,
    keyword: str | None = None,
) -> list[SeriesLibraryAsset]:
    query = db.query(SeriesLibraryAsset).filter(SeriesLibraryAsset.series_id == series_id)
    if asset_type:
        query = query.filter(SeriesLibraryAsset.asset_type == asset_type)
    if keyword:
        needle = normalize_name(keyword)
        if needle:
            query = query.filter(SeriesLibraryAsset.normalized_name.contains(needle))
    return query.order_by(
        SeriesLibraryAsset.asset_type.asc(), SeriesLibraryAsset.name.asc()
    ).all()


def get_item(db: Session, series_id: str, item_id: str) -> SeriesLibraryAsset:
    row = db.get(SeriesLibraryAsset, item_id)
    if row is None or row.series_id != series_id:
        raise errors.biz_error(
            code="series_library_item_not_found", http=404, message="公共素材不存在"
        )
    return row


def rename_item(
    db: Session, *, series_id: str, item_id: str, name: str
) -> SeriesLibraryAsset:
    row = get_item(db, series_id, item_id)
    display_name = (name or "").strip()[:200]
    normalized = normalize_name(display_name)
    if not normalized:
        raise errors.invalid_request("公共素材必须有名称")
    conflict = (
        db.query(SeriesLibraryAsset)
        .filter(
            SeriesLibraryAsset.series_id == series_id,
            SeriesLibraryAsset.asset_type == row.asset_type,
            SeriesLibraryAsset.normalized_name == normalized,
            SeriesLibraryAsset.id != row.id,
        )
        .first()
    )
    if conflict is not None:
        raise errors.biz_error(
            code="series_library_name_conflict",
            http=409,
            message=f"公共素材库已有同名条目「{conflict.name}」，请换一个名称",
        )
    row.name = display_name
    row.normalized_name = normalized
    db.commit()
    db.refresh(row)
    return row


def delete_item(db: Session, *, series_id: str, item_id: str) -> None:
    row = get_item(db, series_id, item_id)
    db.delete(row)
    db.commit()


def replace_item_image(
    db: Session,
    *,
    series_id: str,
    item_id: str,
    data: bytes,
    filename: str | None,
) -> SeriesLibraryAsset:
    """上传替换公共素材图片：只改公共副本与缩略图，不追溯已引入的集。"""
    item = get_item(db, series_id, item_id)
    suffix = Path(filename or "").suffix.lower() or ".png"
    if suffix not in (".png", ".jpg", ".jpeg", ".webp", ".bmp"):
        raise errors.invalid_request("仅支持 png / jpg / webp / bmp 图片")
    file_path, thumb_path = _write_library_bytes(series_id, item.id, data, suffix)
    item.file_path = file_path
    item.thumb_path = thumb_path
    db.commit()
    db.refresh(item)
    return item


def sync_project_assets(
    db: Session, project_id: str, *, commit: bool = True, approved_only: bool = True
) -> dict[str, Any]:
    """把本集项目已生成的角色/场景/道具同步进公共素材库。

    - approved_only=True（默认，新流程纪律）：公共库没有同名条目时才复制；
      已有同名条目**不覆盖**，只把本集产物登记为该系列实体的候选版本，等待审核；
    - approved_only=False（历史 legacy_script 兼容路径）：同名条目直接用新产物覆盖；
    - 跳过：由公共库引入的副本（避免自我覆盖）以及没有图片文件的实体。
    """
    episode = (
        db.query(SeriesEpisode)
        .filter(SeriesEpisode.project_id == project_id)
        .first()
    )
    if episode is None:
        return {"created": 0, "updated": 0, "skipped": 0, "note": "非连续集项目"}
    series = db.get(Series, episode.series_id)
    if series is None:
        return {"created": 0, "updated": 0, "skipped": 0, "note": "连续集不存在"}

    created = 0
    updated = 0
    skipped = 0
    for asset_type, model in _ENTITY_MODEL.items():
        pointer = _ENTITY_POINTER[asset_type]
        name_attr = _ENTITY_NAME_COLUMN[asset_type]
        entities = db.query(model).filter(model.project_id == project_id).all()
        for entity in entities:
            asset = db.get(Asset, getattr(entity, pointer) or "")
            if asset is None or asset.asset_type != asset_type or asset.validity != "current":
                skipped += 1
                continue
            snapshot = dict(asset.input_snapshot or {})
            # 这张图本身就是从公共库引入的快照：不再反向覆盖公共库
            if snapshot.get("source_series_library_asset_id"):
                skipped += 1
                continue
            source = _abs_path(asset.file_path)
            if source is None or not source.exists():
                skipped += 1
                continue

            display_name = str(asset.name or getattr(entity, name_attr) or "").strip()[:200]
            normalized = normalize_name(display_name)
            if not normalized:
                skipped += 1
                continue

            item = (
                db.query(SeriesLibraryAsset)
                .filter(
                    SeriesLibraryAsset.series_id == series.id,
                    SeriesLibraryAsset.asset_type == asset_type,
                    SeriesLibraryAsset.normalized_name == normalized,
                )
                .first()
            )
            if item is None:
                item_id = ids.series_library_asset_id()
                file_path, thumb_path = _write_library_file(series.id, item_id, source)
                voice_fields: dict[str, Any] = {}
                if asset_type == "character":
                    voice_fields = _approved_voice_snapshot(
                        db,
                        series_id=series.id,
                        item_id=item_id,
                        project_id=project_id,
                        character_id=entity.id,
                    )
                db.add(
                    SeriesLibraryAsset(
                        id=item_id,
                        series_id=series.id,
                        asset_type=asset_type,
                        name=display_name,
                        normalized_name=normalized,
                        file_path=file_path,
                        thumb_path=thumb_path,
                        source_episode_id=episode.id,
                        source_asset_id=asset.id,
                        created_at=_now(),
                        **voice_fields,
                    )
                )
                created += 1
                if voice_fields:
                    db.flush()
                    new_item = db.get(SeriesLibraryAsset, item_id)
                    if new_item is not None:
                        _sync_library_voice_to_episodes(
                            db, new_item, skip_project_id=project_id
                        )
            elif approved_only:
                # 同名不覆盖公共副本：只登记为该系列实体的候选版本（等待审核）
                _register_candidate_version(
                    db, series=series, asset=asset, asset_type=asset_type, display_name=display_name
                )
                skipped += 1
            else:
                file_path, thumb_path = _write_library_file(series.id, item.id, source)
                item.file_path = file_path
                item.thumb_path = thumb_path
                item.source_episode_id = episode.id
                item.source_asset_id = asset.id
                updated += 1
    db.flush()
    if commit:
        db.commit()
    return {
        "series_id": series.id,
        "episode_id": episode.id,
        "project_id": project_id,
        "created": created,
        "updated": updated,
        "skipped": skipped,
    }


# ---------------------------------------------------------------- 同名自动引入


def _register_candidate_version(
    db: Session, *, series: Series, asset: Asset, asset_type: str, display_name: str
) -> SeriesAsset | None:
    """同名不覆盖：把本集新产物登记为系列实体候选视觉版本（不改 approved / 公共库）。"""
    normalized = normalize_name(display_name)
    rows = (
        db.query(SeriesAsset)
        .filter(
            SeriesAsset.series_id == series.id,
            SeriesAsset.asset_type == asset_type,
            SeriesAsset.lifecycle_status == "active",
        )
        .all()
    )
    for row in rows:
        keys = {normalize_name(row.canonical_name)}
        keys.update(normalize_name(a) for a in (row.aliases or []))
        if normalized in keys:
            row.canonical_asset_id = asset.id
            row.canonical_asset_version = asset.version
            row.updated_at = _now()
            db.flush()
            return row
    return None


def _entity_candidate_names(
    db: Session, series_id: str, asset_type: str, entity_name: str
) -> set[str]:
    """候选名集合 = {name} ∪ 括号别名 ∪ 匹配系列实体的标准名与别名。"""
    main, bracket_aliases = split_entity_alias(entity_name)
    candidates = {entity_name, main, *bracket_aliases}
    candidates = {c for c in candidates if c and c.strip()}
    norm_candidates = {normalize_name(c) for c in candidates}
    identities = (
        db.query(SeriesAsset)
        .filter(
            SeriesAsset.series_id == series_id,
            SeriesAsset.asset_type == asset_type,
            SeriesAsset.lifecycle_status == "active",
        )
        .all()
    )
    for row in identities:
        keys = {normalize_name(row.canonical_name)}
        keys.update(normalize_name(a) for a in (row.aliases or []))
        if keys & norm_candidates:
            candidates.add(row.canonical_name)
            candidates.update(row.aliases or [])
    return {c for c in candidates if c}


def _find_library_item_by_names(
    db: Session,
    *,
    series_id: str,
    asset_type: str,
    candidate_names: set[str],
) -> SeriesLibraryAsset | None:
    norm_names = {normalize_name(n) for n in candidate_names if normalize_name(n)}
    if not norm_names:
        return None
    rows = (
        db.query(SeriesLibraryAsset)
        .filter(
            SeriesLibraryAsset.series_id == series_id,
            SeriesLibraryAsset.asset_type == asset_type,
        )
        .order_by(SeriesLibraryAsset.created_at.asc())
        .all()
    )
    for row in rows:
        if row.normalized_name in norm_names:
            return row
    return None


def bind_series_entities(db: Session, project_id: str, *, commit: bool = True) -> dict[str, Any]:
    """解析确认后把本集项目实体按标准名+别名绑定到系列实体表。

    匹配不上则作为 draft 文字实体进入实体表待确认；已有审核通过图片的实体标记
    skip_generation（本集不再出图）。应在本集 `import_matches_for_project` 之前调用。
    """
    episode = (
        db.query(SeriesEpisode)
        .filter(SeriesEpisode.project_id == project_id)
        .first()
    )
    if episode is None:
        return {"bound": [], "matched": 0, "created_entities": 0, "note": "非连续集项目"}
    series = db.get(Series, episode.series_id)
    if series is None:
        return {"bound": [], "matched": 0, "created_entities": 0, "note": "连续集不存在"}
    # 先判定基线门：若此刻基线恰好已全部入库，本批新增实体按增量处理
    asset_gate_service.ensure_assets_gate_passed(db, series)
    incremental = series.assets_gate_passed_at is not None
    now = _now()
    existing_entities = (
        db.query(SeriesAsset)
        .filter(
            SeriesAsset.series_id == series.id,
            SeriesAsset.lifecycle_status == "active",
            SeriesAsset.entity_status.notin_(("merged", "archived")),
        )
        .all()
    )
    matched = 0
    created_entities = 0
    bound: list[dict[str, Any]] = []
    for asset_type, model in _ENTITY_MODEL.items():
        name_attr = _ENTITY_NAME_COLUMN[asset_type]
        entities = db.query(model).filter(model.project_id == project_id).all()
        for entity in entities:
            entity_name = str(getattr(entity, name_attr) or "").strip()
            if not entity_name:
                continue
            cand_names = {entity_name, *split_entity_alias(entity_name)[1]}
            cand_norms = {normalize_name(c) for c in cand_names if c}
            series_asset = None
            for row in existing_entities:
                if row.asset_type != asset_type:
                    continue
                keys = {normalize_name(row.canonical_name)}
                keys.update(normalize_name(a) for a in (row.aliases or []))
                if keys & cand_norms:
                    series_asset = row
                    break
            if series_asset is None:
                main, bracket_aliases = split_entity_alias(entity_name)
                series_asset = SeriesAsset(
                    id=ids.series_asset_id(),
                    series_id=series.id,
                    asset_id=None,
                    first_episode_id=episode.id,
                    last_seen_episode_id=episode.id,
                    created_at=now,
                    asset_type=asset_type,
                    canonical_name=(main or entity_name)[:200],
                    aliases=bracket_aliases,
                    description=getattr(entity, "description", None),
                    appearance=getattr(entity, "appearance", None),
                    lifecycle_status="active",
                    entity_status="confirmed" if incremental else "draft",
                    is_incremental=incremental,
                    source_chapters=[episode.episode_number],
                    updated_at=now,
                )
                db.add(series_asset)
                db.flush()
                existing_entities.append(series_asset)
                created_entities += 1
            else:
                matched += 1
                series_asset.last_seen_episode_id = episode.id
                if not series_asset.first_episode_id:
                    series_asset.first_episode_id = episode.id
                _appearance = getattr(entity, "appearance", None)
                if _appearance and not series_asset.appearance:
                    series_asset.appearance = _appearance
                series_asset.updated_at = now
            skip_generation = bool(series_asset.approved_asset_version)
            binding = (
                db.query(SeriesEntityBinding)
                .filter(
                    SeriesEntityBinding.episode_id == episode.id,
                    SeriesEntityBinding.entity_type == asset_type,
                    SeriesEntityBinding.entity_id == entity.id,
                )
                .first()
            )
            if binding is None:
                binding = SeriesEntityBinding(
                    id=ids.new_id("seb"),
                    series_id=series.id,
                    episode_id=episode.id,
                    project_id=project_id,
                    entity_type=asset_type,
                    entity_id=entity.id,
                    entity_name=entity_name,
                    series_asset_id=series_asset.id,
                    skip_generation=skip_generation,
                    created_at=now,
                    updated_at=now,
                )
                db.add(binding)
            else:
                binding.entity_name = entity_name
                binding.series_asset_id = series_asset.id
                binding.skip_generation = skip_generation
                binding.updated_at = now
            bound.append(
                {
                    "entity_type": asset_type,
                    "entity_id": entity.id,
                    "entity_name": entity_name,
                    "series_asset_id": series_asset.id,
                    "canonical_name": series_asset.canonical_name,
                    "skip_generation": skip_generation,
                }
            )
    db.flush()
    if commit:
        db.commit()
    return {
        "episode_id": episode.id,
        "series_id": series.id,
        "project_id": project_id,
        "bound": bound,
        "matched": matched,
        "created_entities": created_entities,
    }


def entity_generation_skipped(
    db: Session, project_id: str, entity_type: str, entity_id: str
) -> bool:
    row = (
        db.query(SeriesEntityBinding)
        .filter(
            SeriesEntityBinding.project_id == project_id,
            SeriesEntityBinding.entity_type == entity_type,
            SeriesEntityBinding.entity_id == entity_id,
        )
        .first()
    )
    return bool(row and row.skip_generation)


def _existing_imported_asset(
    db: Session, project_id: str, library_item_id: str
) -> Asset | None:
    rows = (
        db.query(Asset)
        .filter(
            Asset.project_id == project_id,
            Asset.validity == "current",
            Asset.input_snapshot.isnot(None),
        )
        .all()
    )
    for row in rows:
        snapshot = row.input_snapshot or {}
        if snapshot.get("source_series_library_asset_id") == library_item_id:
            return row
    return None


def _next_asset_version(db: Session, project_id: str, asset_type: str, name: str) -> int:
    current = (
        db.query(func.max(Asset.version))
        .filter(
            Asset.project_id == project_id,
            Asset.asset_type == asset_type,
            Asset.name == name,
        )
        .scalar()
    )
    return int(current or 0) + 1


def _copy_library_into_project(
    db: Session,
    *,
    project: Project,
    item: SeriesLibraryAsset,
    asset_type: str,
    name: str,
) -> Asset:
    """把公共素材复制成该集 Project 的一张独立资产（快照，不共享活文件）。"""
    source = _abs_path(item.file_path)
    if source is None or not source.exists():
        raise errors.invalid_request(f"公共素材「{item.name}」的图片文件不存在")

    version = _next_asset_version(db, project.id, asset_type, name)
    asset_id = ids.asset_id()
    target = (
        Path(get_settings().media_dir)
        / "series_library_imports"
        / project.id
        / f"{item.id}_{asset_id}_v{version}{source.suffix or '.png'}"
    )
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(source, target)

    thumb_path: str | None = None
    try:
        from app.services.thumbnail import make_thumb

        thumb_path = _absolute_thumb(make_thumb(str(target), target.stem))
    except Exception:  # noqa: BLE001 - 缩略图失败不影响引入
        thumb_path = None

    row = Asset(
        id=asset_id,
        project_id=project.id,
        asset_type=asset_type,
        name=name[:200],
        version=version,
        file_path=_stored_rel(target),
        thumb_path=thumb_path,
        validity="current",
        review_status=None,
        input_snapshot={
            "source_series_library_asset_id": item.id,
            "source_series_library_name": item.name,
            "source_file_path": item.file_path,
            "imported_at": _now().isoformat(),
        },
        updated_at=_now(),
    )
    db.add(row)
    db.flush()
    return row


def import_matches_for_project(db: Session, project_id: str) -> dict[str, Any]:
    """按同名把公共素材引入本集项目；只填空指针，重复执行幂等。"""
    episode = db.query(SeriesEpisode).filter(SeriesEpisode.project_id == project_id).first()
    if episode is None:
        return {"imported": 0, "skipped": 0, "note": "该项目不属于任何连续集"}
    project = db.get(Project, project_id)
    if project is None or project.deleted_at is not None:
        return {"imported": 0, "skipped": 0, "note": "项目不存在或已删除"}

    imported: list[dict[str, Any]] = []
    skipped = 0
    voice_inherited = 0
    for asset_type, model in _ENTITY_MODEL.items():
        pointer = _ENTITY_POINTER[asset_type]
        name_attr = _ENTITY_NAME_COLUMN[asset_type]
        entities = db.query(model).filter(model.project_id == project_id).all()
        for entity in entities:
            entity_name = str(getattr(entity, name_attr) or "").strip()
            if not entity_name:
                skipped += 1
                continue
            if getattr(entity, pointer):
                skipped += 1
                continue

            # 别名匹配：候选名 = 名称 ∪ 括号别名 ∪ 系列实体标准名与别名
            candidate_names = _entity_candidate_names(
                db, episode.series_id, asset_type, entity_name
            )
            item = _find_library_item_by_names(
                db,
                series_id=episode.series_id,
                asset_type=asset_type,
                candidate_names=candidate_names,
            )
            if item is None:
                continue

            existing = _existing_imported_asset(db, project_id, item.id)
            if existing is not None:
                _attach_asset_to_entity(
                    db,
                    project_id=project_id,
                    asset_type=asset_type,
                    entity_name=entity_name,
                    entity_id=entity.id,
                    local_asset=existing,
                )
                if _inherit_library_voice(
                    db, project_id=project_id, entity=entity, item=item
                ):
                    voice_inherited += 1
                skipped += 1
                continue

            try:
                local = _copy_library_into_project(
                    db, project=project, item=item, asset_type=asset_type, name=entity_name
                )
            except HTTPException:
                skipped += 1
                continue
            attach = _attach_asset_to_entity(
                db,
                project_id=project_id,
                asset_type=asset_type,
                entity_name=entity_name,
                entity_id=entity.id,
                local_asset=local,
            )
            inherited_voice = _inherit_library_voice(
                db, project_id=project_id, entity=entity, item=item
            )
            if inherited_voice:
                voice_inherited += 1
            imported.append(
                {
                    "asset_id": local.id,
                    "asset_type": asset_type,
                    "name": local.name,
                    "library_item_id": item.id,
                    "attached": bool(attach.get("attached")),
                    "voice_inherited": bool(inherited_voice),
                }
            )

    db.commit()
    return {
        "episode_id": episode.id,
        "series_id": episode.series_id,
        "project_id": project_id,
        "imported": len(imported),
        "voice_inherited": voice_inherited,
        "skipped": skipped,
        "items": imported,
    }
