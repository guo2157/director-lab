"""生产进度派生：ARCHITECTURE.md §4.1 current_stage 推导规则（按顺序取第一个满足条件的值）。

产物具备判定（§4.2）：存在指定 asset_type 且来源任务 succeeded 的产物；
不使用 asset_ref 单独判定，须结合资产与来源任务状态。
"""
from sqlalchemy import func
from sqlalchemy.orm import Session

from app.models import Asset, AssetRef, Character, Job, JobEvent, Project, Scene, ScriptVersion, Shot


def job_progress_percent(payload: dict | None) -> int | None:
    """job.progress 事件 payload（value/max）换算 0-100；缺值或非法时返回 None。"""
    if not payload:
        return None
    value = payload.get("value")
    maxv = payload.get("max")
    if not isinstance(value, (int, float)) or not isinstance(maxv, (int, float)) or maxv <= 0:
        return None
    return max(0, min(100, round(value / maxv * 100)))


def latest_progress_percents(db: Session, job_ids: list[str]) -> dict[str, int]:
    """批量取多个任务的最新 job.progress 百分比（一次聚合查询，避免逐任务查询）。

    仅用于 running 任务：同一任务可能有多次 progress 事件，取 event_seq 最大的一条。
    """
    if not job_ids:
        return {}
    latest_seq = (
        db.query(JobEvent.job_id.label("job_id"), func.max(JobEvent.event_seq).label("max_seq"))
        .filter(JobEvent.job_id.in_(job_ids), JobEvent.event_type == "job.progress")
        .group_by(JobEvent.job_id)
        .subquery()
    )
    rows = (
        db.query(JobEvent.job_id, JobEvent.payload)
        .join(latest_seq, JobEvent.event_seq == latest_seq.c.max_seq)
        .all()
    )
    out: dict[str, int] = {}
    for job_id, payload in rows:
        pct = job_progress_percent(payload)
        if pct is not None:
            out[job_id] = pct
    return out


def _shot_has_current_asset(db: Session, shot_id: str, asset_type: str) -> bool:
    """镜头是否具备指定类型的产物（来源任务 succeeded）。"""
    rows = (
        db.query(Asset)
        .join(Job, Job.id == Asset.source_job_id)
        .filter(
            Job.shot_id == shot_id,
            Asset.asset_type == asset_type,
            Job.status == "succeeded",
        )
        .count()
    )
    return rows > 0


def count_shot_assets(db: Session, project: Project, asset_type: str) -> int:
    """统计项目内已具备指定镜头产物（分镜图/分镜视频）的镜头数。

    批量口径（一次聚合），供项目详情的分阶段进度展示：分镜图阶段展示
    「分镜图 4/5」，而不是等视频完成才从 0 跳到 5。
    """
    return int(
        db.query(func.count(func.distinct(Job.shot_id)))
        .select_from(Asset)
        .join(Job, Job.id == Asset.source_job_id)
        .join(Shot, Shot.id == Job.shot_id)
        .join(Scene, Scene.id == Shot.scene_id)
        .filter(
            Scene.project_id == project.id,
            Asset.asset_type == asset_type,
            Job.status == "succeeded",
        )
        .scalar()
        or 0
    )


def derive_progress(db: Session, project: Project) -> tuple[int, int, str]:
    """返回 (shot_total, shot_done, current_stage)。"""
    shots = (
        db.query(Shot)
        .join(Scene, Shot.scene_id == Scene.id)
        .filter(Scene.project_id == project.id)
        .all()
    )
    shot_total = len(shots)
    shot_done = sum(1 for s in shots if s.status == "done")

    # 规则 1：未评估或剧本已变更 → 需要重新评估
    # 例外：已经解析出镜头的项目视为剧本已可用（剧本一体化分析不一定经过文字评估这一步，
    # 若只看 estimated_text_hash 会把「已有分镜/已出视频」的项目永远判在 estimate，
    # 导致 Agent 对项目进度给出「当前项目还没有可用的剧本」这种明显错误的结论）
    if shot_total == 0 and (
        not project.estimated_text_hash or not project.current_script_version_id
    ):
        return shot_total, shot_done, "estimate"
    if shot_total == 0 and project.current_script_version_id:
        sv = db.get(ScriptVersion, project.current_script_version_id)
        if sv is None or sv.content_hash != project.estimated_text_hash:
            return shot_total, shot_done, "estimate"

    # 规则 2：已评估但不存在解析任务（script_agent 与 parse 均计入）
    parse_jobs = db.query(Job).filter(
        Job.project_id == project.id,
        Job.job_type.in_(["parse", "script_agent"]),
    ).count()
    if parse_jobs == 0:
        return shot_total, shot_done, "select_range"

    # 规则 3：存在解析任务但镜头数为 0
    if shot_total == 0:
        return shot_total, shot_done, "parse"

    # 规则 4：存在角色定妆图为空（项目级判定）
    missing_portrait = (
        db.query(Character)
        .filter(Character.project_id == project.id, Character.portrait_asset_id.is_(None))
        .count()
    )
    if missing_portrait > 0:
        return shot_total, shot_done, "characters"

    # 规则 5：全部角色具备定妆图，但存在场景基准图为空（项目级判定）
    missing_baseline = (
        db.query(Scene)
        .filter(Scene.project_id == project.id, Scene.baseline_asset_id.is_(None))
        .count()
    )
    if missing_baseline > 0:
        return shot_total, shot_done, "scenes"

    # 规则 5.5 已删除：公共资产齐全后不再需要人工审核，直接进入分镜图阶段。
    # 阶段审核机制取消（2026-11），assets_review 阶段不再由 derive_progress 产出
    # （枚举值保留在 STAGE_ORDER 中兼容旧数据与前端映射）。
    #
    # 规则 6：存在分镜图未生成的镜头。逐镜人工确认（keyframe_confirmed）已取消，
    # 只看「这一镜是否已有当前有效分镜图」。
    for s in shots:
        if not _shot_has_current_asset(db, s.id, "keyframe"):
            return shot_total, shot_done, "keyframes"

    # 规则 7：分镜图全部完成，但存在视频未完成的镜头
    for s in shots:
        if not _shot_has_current_asset(db, s.id, "clip"):
            return shot_total, shot_done, "clips"

    # 规则 10-12：合成与导出（阶段 6 完整落地，此处按表记录判定）
    # 先于规则 8/9 判定：合成门禁只要求分镜视频与分镜图审核，不要求 TTS 音频
    # （H3 VA 无音轨时允许静音成片）。若仍先判 audio，用户合成并导出后
    # current_stage 会永远停在 audio，左栏第 6 步一直显示「未开始」。
    from app.models import Composition, Export

    comp = (
        db.query(Composition)
        .filter(
            Composition.project_id == project.id,
            Composition.status.in_(("done", "succeeded")),
            Composition.stale.is_(False),
        )
        .order_by(Composition.created_at.desc())
        .first()
    )
    if comp is not None:
        exp = (
            db.query(Export)
            .filter(Export.composition_id == comp.id, Export.status.in_(("done", "succeeded")))
            .first()
        )
        if exp is None:
            return shot_total, shot_done, "export"
        return shot_total, shot_done, "done"

    # 规则 8/9：音频检查与音画容差（音频中间态按不具备处理）
    # H3 VA 的音轨内嵌在 clip 中、不产生 audio 资产，必须复用镜头完成度口径判定
    from app.services.shot_state import shot_audio_ready

    for s in shots:
        if s.shot_kind in ("dialogue", "narration"):
            if not shot_audio_ready(db, s, has_clip=True):
                return shot_total, shot_done, "audio"
            if s.av_sync_delta is not None and s.status == "review":
                return shot_total, shot_done, "audio"

    return shot_total, shot_done, "compose"
