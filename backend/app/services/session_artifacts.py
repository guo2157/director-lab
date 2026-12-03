"""会话产物回写：把生成结果写成 assistant 消息的结构化产物（payload.artifacts）。

职责边界：
- 只负责「构造产物描述 + 写消息 + 发 workspace 事件」，不做业务决策
- 不提交事务：所有函数只 add + flush，由调用方 commit（与业务写入同事务）
- 同一 job_id 在会话内只回写一条消息，避免聊天气泡重复
- 同一批提交（job 创建时间相近、同 job_type）的产物合并到同一条消息，
  避免 8 镜分镜视频产生 8 条几乎相同的「生成完成」气泡

产物类型：
- asset（角色/场景/道具等资产图）、keyframe（分镜图）、clip（分镜视频）、
  compose（合成成片）、export（导出成片）
"""
from __future__ import annotations

from datetime import datetime, timedelta
from pathlib import Path

from sqlalchemy import func
from sqlalchemy.orm import Session

from app.core.config import get_settings, stored_path
from app.models.agent import AgentMessage, AgentSession
from app.models.ids import agent_message_id
from app.models.production import Asset, Composition, Export, Job
from app.services.workspace_event import write_workspace_event

# 资产类型 → 产物类型；未登记的类型（音频、首尾帧等）不回写聊天
ARTIFACT_KIND_BY_TYPE: dict[str, str] = {
    "character": "asset",
    "prop": "asset",
    "scene": "asset",
    "keyframe": "keyframe",
    "clip": "clip",
    "video": "clip",
}

# 前端分组固定顺序
ARTIFACT_ORDER: tuple[str, ...] = ("asset", "keyframe", "clip", "compose", "export")

# 文案量词
_KIND_UNIT: dict[str, str] = {
    "asset": "资产图",
    "keyframe": "分镜图",
    "clip": "分镜视频",
    "compose": "合成成片",
    "export": "导出成片",
}

# 批量合并：只有资产/分镜图/分镜视频走同一批聚合（合成/导出保留各自的完成文案）
_MERGEABLE_KINDS = {"asset", "keyframe", "clip"}
# 同一批提交的判定窗口：接口在一次请求里连续建 Job，创建时间只差毫秒级；
# 30 秒足够覆盖实体编译耗时，又不会把用户两次独立操作合并。
_BATCH_MERGE_WINDOW = timedelta(seconds=30)


def media_playback_url(file_path: str | None) -> str | None:
    """把存库路径归一化为 /api/media/{相对 media_dir 的 posix 路径}。

    兼容三种存储口径：
    - 绝对路径（在 media_dir 之下）
    - 相对 backend 根且带 media_dir 前缀（data/media/xxx.mp4）
    - 直接相对 media_dir 的文件名（cmp_xxx.mp4）
    """
    if not file_path:
        return None
    raw = str(file_path).replace("\\", "/").strip()
    if not raw:
        return None
    media_dir = stored_path(get_settings().media_dir)
    try:
        media_abs = media_dir.resolve()
    except OSError:
        media_abs = media_dir
    p = Path(raw)
    candidates: list[Path] = []
    if p.is_absolute():
        candidates.append(p)
    else:
        candidates.append(media_abs / p)
        candidates.append(Path.cwd() / p)
    for cand in candidates:
        try:
            resolved = cand.resolve()
        except OSError:
            continue
        try:
            rel = resolved.relative_to(media_abs)
        except ValueError:
            continue
        return "/api/media/" + rel.as_posix()
    # 无法归一化：退化为 media_dir 下的文件名（明确 404 好过拼出错误路径）
    return "/api/media/" + Path(raw).name


def _asset_urls(asset: Asset) -> dict:
    return {
        "thumb_url": f"/api/assets/{asset.id}/file?thumb=true",
        "playback_url": f"/api/assets/{asset.id}/file",
        "download_url": f"/api/assets/{asset.id}/file?download=true",
    }


def build_asset_artifact(asset: Asset) -> dict | None:
    """单个资产 → 产物描述；非可展示类型返回 None。"""
    kind = ARTIFACT_KIND_BY_TYPE.get(asset.asset_type or "")
    if kind is None:
        return None
    item: dict = {
        "kind": kind,
        "project_id": asset.project_id,
        "name": asset.name or "",
        "asset_id": asset.id,
        "asset_type": asset.asset_type or "",
        "version": asset.version,
        "review_status": asset.review_status,
        **_asset_urls(asset),
    }
    # keyframe/clip 的 entity_id 即镜头 id；重新生成依赖它
    if asset.entity_id and (asset.entity_type == "shot" or kind in ("keyframe", "clip")):
        item["shot_id"] = asset.entity_id
    if kind == "clip" and not asset.thumb_path:
        item["thumb_url"] = None
    return item


def build_asset_artifacts(db: Session, assets: list[Asset]) -> list[dict]:
    """资产行列表 → 产物描述列表（按输入顺序去重）。"""
    seen: set[str] = set()
    out: list[dict] = []
    for a in assets:
        if a is None or a.id in seen:
            continue
        item = build_asset_artifact(a)
        if item is None:
            continue
        seen.add(a.id)
        out.append(item)
    return out


def build_compose_artifact(
    db: Session, project_id: str, composition_id: str | None
) -> dict | None:
    """合成记录 → 产物描述；无可用播放地址时返回 None。"""
    if not composition_id:
        return None
    comp = db.get(Composition, composition_id)
    if comp is None or comp.project_id != project_id:
        return None
    playback = media_playback_url(comp.file_path)
    if playback is None:
        return None
    name = f"第 {comp.episode} 集合成成片" if comp.episode else "合成成片"
    return {
        "kind": "compose",
        "project_id": comp.project_id,
        "composition_id": comp.id,
        "episode": comp.episode,
        "duration": comp.duration,
        "name": name,
        "thumb_url": None,
        "playback_url": playback,
        "download_url": None,
    }


def build_export_artifact(
    db: Session, project_id: str, export_id: str | None
) -> dict | None:
    """导出记录 → 产物描述；文件未生成时返回 None。"""
    if not export_id:
        return None
    row = db.get(Export, export_id)
    if row is None or row.project_id != project_id or not row.file_name:
        return None
    return {
        "kind": "export",
        "project_id": row.project_id,
        "export_id": row.id,
        "composition_id": row.composition_id,
        "name": row.file_name,
        "size": row.size,
        "thumb_url": None,
        "playback_url": media_playback_url(row.file_name),
        "download_url": f"/api/exports/{row.id}/download",
    }


def describe_artifacts(artifacts: list[dict], prefix: str = "生成完成") -> str:
    """按产物类型聚合的确定性文案（不出现跳页引导）。"""
    counts: dict[str, int] = {}
    for item in artifacts:
        kind = item.get("kind") or ""
        counts[kind] = counts.get(kind, 0) + 1
    parts = [
        f"{_KIND_UNIT.get(kind, kind)} {counts[kind]} 个"
        for kind in ARTIFACT_ORDER
        if counts.get(kind)
    ]
    if not parts:
        return prefix
    return f"{prefix}：" + "、".join(parts)


def _legacy_refs(artifacts: list[dict]) -> list[dict]:
    """asset_refs 兼容字段：仅图片/视频资产（历史消息渲染回退用）。"""
    return [
        {
            "asset_id": item["asset_id"],
            "asset_type": item.get("asset_type") or "",
            "name": item.get("name") or "",
            "has_thumb": item.get("kind") in ("asset", "keyframe"),
        }
        for item in artifacts
        if item.get("asset_id")
    ]


def has_notice(db: Session, session_id: str, job_key: str) -> bool:
    """同一 job 是否已在该会话写过产物/结果消息（与编排层判重同语义）。"""
    rows = (
        db.query(AgentMessage)
        .filter(AgentMessage.session_id == session_id, AgentMessage.role == "assistant")
        .all()
    )
    for m in rows:
        payload = m.payload or {}
        if payload.get("job_id") == job_key or job_key in (payload.get("job_ids") or []):
            return True
    return False


def _artifact_keys(artifacts: list[dict]) -> set[tuple]:
    """产物身份键：同一产物（同 id 同版本）只应提示一次。"""
    keys: set[tuple] = set()
    for item in artifacts:
        uid = item.get("asset_id") or item.get("composition_id") or item.get("export_id")
        if not uid:
            continue
        keys.add((item.get("kind"), uid, item.get("version")))
    return keys


def _notified_artifact_keys(db: Session, session_id: str) -> set[tuple]:
    """会话内已提示过的产物身份键（用于跨 job 去重）。"""
    rows = (
        db.query(AgentMessage.payload)
        .filter(AgentMessage.session_id == session_id, AgentMessage.role == "assistant")
        .all()
    )
    keys: set[tuple] = set()
    for (payload,) in rows:
        for item in (payload or {}).get("artifacts") or []:
            uid = item.get("asset_id") or item.get("composition_id") or item.get("export_id")
            if uid:
                keys.add((item.get("kind"), uid, item.get("version")))
    return keys


def _find_merge_target(
    db: Session, session_id: str, source: str, job: Job | None
) -> AgentMessage | None:
    """找同一批提交对应的最近一条产物消息（没有则返回 None）。

    项目页/资产库批量生成会为每个实体各建一个 Job；若每个 Job 完成都回写一条
    消息，8 镜分镜视频就会刷出 8 条几乎相同的「生成完成」气泡。这里按
    「同来源 + 同 job_type + job 创建时间相差 ≤30s」判定同一批，把产物追加到
    已存在的气泡上，前端刷新该气泡即可看到累计结果。
    """
    if job is None or source != "asset_library" or job.created_at is None:
        return None
    rows = (
        db.query(AgentMessage)
        .filter(AgentMessage.session_id == session_id, AgentMessage.role == "assistant")
        .order_by(AgentMessage.seq.desc())
        .limit(10)
        .all()
    )
    for message in rows:
        payload = message.payload or {}
        if not payload.get("generated") or payload.get("source") != source:
            continue
        # 带 Task 的消息属于对话任务，各自成条，不参与批量合并
        if payload.get("task_id"):
            return None
        kinds = {item.get("kind") for item in payload.get("artifacts") or []}
        if not kinds or not kinds <= _MERGEABLE_KINDS:
            return None
        old_job = db.get(Job, payload.get("job_id")) if payload.get("job_id") else None
        if old_job is None or old_job.job_type != job.job_type:
            continue
        if old_job.created_at is None:
            continue
        gap = abs((job.created_at - old_job.created_at).total_seconds())
        return message if gap <= _BATCH_MERGE_WINDOW.total_seconds() else None
    return None


def resolve_notify_session(
    db: Session, project_id: str, explicit_session_id: str | None
) -> str | None:
    """显式会话优先（须属同项目且未归档）；否则取项目最近活跃非归档会话。"""
    if explicit_session_id:
        session = db.get(AgentSession, explicit_session_id)
        if (
            session is not None
            and session.status != "archived"
            and session.project_id == project_id
        ):
            return session.id
    session = (
        db.query(AgentSession)
        .filter(
            AgentSession.project_id == project_id,
            AgentSession.status != "archived",
        )
        .order_by(AgentSession.updated_at.desc())
        .first()
    )
    return session.id if session is not None else None


def write_artifact_message(
    db: Session,
    *,
    session_id: str,
    project_id: str,
    content: str,
    artifacts: list[dict],
    job_id: str | None,
    source: str,
    task_id: str | None = None,
) -> str | None:
    """写一条 assistant 产物消息并发送 artifact.generated 事件。

    - 会话不存在或已归档：静默跳过
    - 同一 job_id 已回写过：跳过
    - 同一批提交的产物合并进同一条消息（见 _find_merge_target）
    - 不 commit，由调用方提交
    """
    if not artifacts:
        return None
    session = db.get(AgentSession, session_id)
    if session is None or session.status == "archived":
        return None
    if job_id and has_notice(db, session_id, job_id):
        return None
    # 跨 job 去重：并发/重试产生的重复任务可能指向同一产物，避免聊天里重复气泡
    new_keys = _artifact_keys(artifacts)
    if new_keys and new_keys <= _notified_artifact_keys(db, session_id):
        return None

    def _emit(message_id: str, kinds: list[str]) -> None:
        write_workspace_event(
            db,
            "artifact.generated",
            session_id=session_id,
            project_id=project_id,
            payload={"message_id": message_id, "kinds": kinds, "source": source},
        )

    # 同一批批量提交：把产物追加到已有气泡，避免一镜一条消息刷屏
    merge_target = _find_merge_target(
        db, session_id, source, db.get(Job, job_id) if job_id else None
    )
    if merge_target is not None:
        payload = dict(merge_target.payload or {})
        merged = list(payload.get("artifacts") or [])
        seen = _artifact_keys(merged)
        for item in artifacts:
            key = (
                item.get("kind"),
                item.get("asset_id") or item.get("composition_id") or item.get("export_id"),
                item.get("version"),
            )
            if key in seen:
                continue
            merged.append(item)
            seen.add(key)
        job_ids = list(payload.get("job_ids") or [])
        if payload.get("job_id") and payload["job_id"] not in job_ids:
            job_ids.append(payload["job_id"])
        if job_id and job_id not in job_ids:
            job_ids.append(job_id)
        payload["artifacts"] = merged
        payload["job_ids"] = job_ids
        refs = _legacy_refs(merged)
        if refs:
            payload["asset_refs"] = refs
        merge_target.payload = payload
        merge_target.content = describe_artifacts(merged)
        merge_target.updated_at = datetime.now()
        db.flush()
        kinds = sorted(
            {item.get("kind") or "" for item in artifacts},
            key=lambda k: ARTIFACT_ORDER.index(k) if k in ARTIFACT_ORDER else len(ARTIFACT_ORDER),
        )
        _emit(merge_target.id, kinds)
        return merge_target.id

    max_seq = (
        db.query(func.max(AgentMessage.seq))
        .filter(AgentMessage.session_id == session_id)
        .scalar()
        or 0
    )
    message_id = agent_message_id()
    payload: dict = {
        "artifacts": artifacts,
        "generated": True,
        "job_id": job_id,
        "source": source,
    }
    if task_id:
        payload["task_id"] = task_id
    refs = _legacy_refs(artifacts)
    if refs:
        payload["asset_refs"] = refs
    db.add(
        AgentMessage(
            id=message_id,
            session_id=session_id,
            role="assistant",
            content=content,
            payload=payload,
            seq=int(max_seq) + 1,
            created_at=datetime.now(),
        )
    )
    db.flush()
    kinds = sorted(
        {item.get("kind") or "" for item in artifacts},
        key=lambda k: ARTIFACT_ORDER.index(k) if k in ARTIFACT_ORDER else len(ARTIFACT_ORDER),
    )
    _emit(message_id, kinds)
    return message_id
