"""剧本与解析接口：API.md §5 契约。
- script-versions：保存剧本文本并创建不可变版本
- estimate：评估可制作集数（同步，不调语言模型，结果持久化）
- estimates/{id}/confirm：确认评估与制作范围
- parse：解析剧本（202 长任务，入队后由 worker 调语言模型）
- parse-versions/{id}/confirm：确认候选解析版本（乐观锁原子切换）
纪律：draft 项目首次调用 parse 自动激活（ARCHITECTURE.md §2）；
评估/解析均校验 text 哈希与 script_version_id 一致，不符 409 script_version_conflict。
"""
import hashlib
import threading
from datetime import datetime, timezone

from fastapi import APIRouter, Depends
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.core.database import get_db
from app.models import EpisodeParseRecord, Job, JobEvent, ParseVersion, Project, ScriptEstimate, ScriptVersion
from app.models import ids
from app.schemas.script import (
    EpisodeParseStatusItem, EstimateConfirm, EstimateConfirmOut, EstimateCreate, EstimateOut,
    ParseCreate, ParseJobOut, ParseRetryOut, ParseStatusOut, ParseVersionConfirm, ParseVersionOut,
    ScriptVersionCreate, ScriptVersionOut, SourceReferenceValidate,
)
from app.services import errors
from app.services.script_parse import analyze_script_outline
from app.services.source_index import build_source_index, validate_source_references
from app.services.parse_gate import evaluate_parse_gate

router = APIRouter(prefix="/api/projects", tags=["script"])


def _now() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _hash(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _get_project(db: Session, project_id: str) -> Project:
    p = db.get(Project, project_id)
    if p is None:
        raise errors.project_not_found()
    return p


def _get_script_version(db: Session, sv_id: str) -> ScriptVersion:
    sv = db.get(ScriptVersion, sv_id)
    if sv is None:
        raise errors.script_version_not_found()
    return sv


def _check_text_hash(sv: ScriptVersion, text: str) -> None:
    if _hash(text) != sv.content_hash:
        raise errors.script_version_conflict("text 内容哈希与剧本版本不一致")


def _activate_if_draft(db: Session, p: Project) -> None:
    if p.status == "draft":
        p.status = "active"


@router.post("/{project_id}/script-versions", status_code=201)
def create_script_version(project_id: str, payload: ScriptVersionCreate,
                          db: Session = Depends(get_db)) -> ScriptVersionOut:
    """保存剧本（单版本覆盖）：每项目仅保留一条当前版本，保存时覆盖文本、版本号+1。

    解析完成即锁稿：一旦该项目存在 ``current`` 的 ParseVersion（即已确认的解析结果），
    剧本正文不再允许覆盖。

    为什么必须锁：解析结果（场景/角色/道具/分镜）是由某个确定的剧本正文推导出来的。
    正文一改，已落库的资产就与正文不一致，而资产库、分镜图、合成导出全部建立在这份
    解析结果上 —— 允许改文等于让下游静默失真。用户真要改，走「重新解析」重跑一遍，
    让资产跟着正文一起更新。

    注意锁的判定用 ParseVersion 而不是 ScriptVersion：只要解析过就锁，
    哪怕解析失败（有失败集记录）也锁 —— 此时用户该做的是重新解析，不是偷改正文。
    """
    p = _get_project(db, project_id)
    # 已确认的解析版本存在 → 剧本已锁稿
    locked = (
        db.query(ParseVersion)
        .filter(ParseVersion.project_id == project_id, ParseVersion.status == "current")
        .first()
    )
    if locked is not None:
        raise errors.invalid_state_transition(
            "剧本已解析完成，不可再保存修改。如需调整剧情，请在解析页点「重新解析」"
        )
    sv = (
        db.query(ScriptVersion)
        .filter(ScriptVersion.project_id == project_id)
        .order_by(ScriptVersion.version.desc())
        .first()
    )
    if sv is None:
        sv = ScriptVersion(
            id=ids.script_version_id(), project_id=project_id, version=1,
            content_snapshot=payload.text, content_hash=_hash(payload.text), created_at=_now(),
        )
        db.add(sv)
        p.current_script_version_id = sv.id
    else:
        sv.content_snapshot = payload.text
        sv.content_hash = _hash(payload.text)
        sv.version += 1
        sv.created_at = _now()
        p.current_script_version_id = sv.id
    db.commit()
    return ScriptVersionOut(script_version_id=sv.id, version=sv.version, content_hash=sv.content_hash)


@router.get("/{project_id}/script-versions/current")
def get_current_script_version(project_id: str,
                                db: Session = Depends(get_db)) -> dict:
    """获取当前剧本（单版本覆盖模式）：返回文本与版本信息，供前端回显。"""
    _get_project(db, project_id)
    sv = (
        db.query(ScriptVersion)
        .filter(ScriptVersion.project_id == project_id)
        .order_by(ScriptVersion.version.desc())
        .first()
    )
    if sv is None:
        return {"exists": False, "text": "", "script_version_id": None, "version": None}
    return {
        "exists": True,
        "text": sv.content_snapshot,
        "script_version_id": sv.id,
        "version": sv.version,
    }


def _get_owned_script_version(db: Session, project_id: str, sv_id: str) -> ScriptVersion:
    sv = db.get(ScriptVersion, sv_id)
    if sv is None or sv.project_id != project_id:
        raise errors.script_version_not_found()
    return sv


@router.get("/{project_id}/script-versions/{script_version_id}/source-blocks")
def get_source_blocks(project_id: str, script_version_id: str,
                      db: Session = Depends(get_db)) -> dict:
    _get_project(db, project_id)
    sv = _get_owned_script_version(db, project_id, script_version_id)
    index = build_source_index(
        sv.content_snapshot, script_version_id=sv.id, version=sv.version,
    )
    return index.to_dict()


@router.post("/{project_id}/script-versions/{script_version_id}/source-blocks/validate")
def validate_source_block_references(
    project_id: str, script_version_id: str, payload: SourceReferenceValidate,
    db: Session = Depends(get_db),
) -> dict:
    _get_project(db, project_id)
    sv = _get_owned_script_version(db, project_id, script_version_id)
    index = build_source_index(
        sv.content_snapshot, script_version_id=sv.id, version=sv.version,
    )
    return validate_source_references(
        index, [reference.model_dump() for reference in payload.references],
    )


@router.post("/{project_id}/script-normalize", status_code=200)
def normalize_project_script(project_id: str, payload: dict, db: Session = Depends(get_db)) -> dict:
    """剧本规范化校验（保存前）：把原始素材整理为标准剧本格式，保真前提下做必要补全。

    - 不落库：仅返回优化稿、变更清单与机器校验结果，由用户确认后再保存版本
    - 人物集合守恒与原台词保真由服务端机器校验，blocked=true 时前端需明确提示
    - LLM 失败按 llm_* 错误码返回 502，不产生半成品
    """
    from app.integrations.llm import LLMError
    from app.services.script_writing import normalize_script

    p = _get_project(db, project_id)
    if p.status == "archived":
        raise errors.invalid_state_transition("已归档项目不可校验剧本")
    source_text = (payload.get("source_text") or "").strip()
    if not source_text:
        raise errors.invalid_request("source_text 必填（待校验的剧本素材）")
    if len(source_text) > 50000:
        raise errors.invalid_request("source_text 超过 50000 字符上限")
    try:
        result = normalize_script(source_text, p.settings or {})
    except LLMError as e:
        raise errors.AppError(e.code, e.message, 502)
    return result


@router.post("/{project_id}/script-write", status_code=201)
def write_project_script(project_id: str, payload: dict, db: Session = Depends(get_db)) -> dict:
    """AI 创作/扩写剧本（阶段1）：create（创意→剧本）/ expand（梗概→扩写）。

    - 创作配置取 Project.settings（genre/audience/visual_style/episode_count 等），
      修改配置后由 estimated_text_hash 机制驱动下游失效，不无条件清空资产
    - LLM 失败按 llm_* 错误码返回（不落库半成品）；成功后保存为新剧本版本
    - 已有完整剧本的用户直接走 script-versions 保存，不经本端点
    """
    from app.integrations.llm import LLMError
    from app.services.script_writing import write_script

    p = _get_project(db, project_id)
    if p.status == "archived":
        raise errors.invalid_state_transition("已归档项目不可创作剧本")
    mode = payload.get("mode")
    if mode not in ("create", "expand"):
        raise errors.invalid_request("mode 须为 create 或 expand")
    source_text = (payload.get("source_text") or "").strip()
    if not source_text:
        raise errors.invalid_request("source_text 必填（创意或故事梗概）")
    if len(source_text) > 50000:
        raise errors.invalid_request("source_text 超过 50000 字符上限")
    # LLM 调用（短事务外，与 estimate 同模式）
    try:
        text = write_script(mode, source_text, p.settings or {})
    except LLMError as e:
        raise errors.AppError(e.code, e.message, 502)
    if not text or len(text) < 50:
        raise errors.AppError("llm_invalid_output", "生成剧本内容为空或过短", 502)
    # 保存为新剧本版本（复用 script-versions 覆盖式版本管理）
    sv = (
        db.query(ScriptVersion)
        .filter(ScriptVersion.project_id == project_id)
        .order_by(ScriptVersion.version.desc())
        .first()
    )
    if sv is None:
        sv = ScriptVersion(
            id=ids.script_version_id(), project_id=project_id, version=1,
            content_snapshot=text, content_hash=_hash(text), created_at=_now(),
        )
        db.add(sv)
    else:
        sv.content_snapshot = text
        sv.content_hash = _hash(text)
        sv.version += 1
        sv.created_at = _now()
    p.current_script_version_id = sv.id
    db.commit()
    return {
        "script_version_id": sv.id,
        "version": sv.version,
        "content_hash": sv.content_hash,
        "mode": mode,
        "text": text,
    }


@router.post("/{project_id}/script-evaluate", status_code=200)
def evaluate_project_script(project_id: str, payload: dict, db: Session = Depends(get_db)) -> dict:
    """剧本质量评估（阶段2）：调用 LLM 生成结构化评估报告。

    - 评估维度：优点、问题、修改建议、制作风险、剧情漏洞检测、总体评分、总结
    - 在 analyze_script_outline LLM 大纲分析基础上注入基础数据，LLM 进行深度质量评估
    - LLM 失败按 llm_* 错误码返回 502，不落库半成品
    - 评估为只读操作，不修改剧本版本或项目状态
    """
    from app.integrations.llm import LLMError
    from app.services.script_evaluation import evaluate_script

    p = _get_project(db, project_id)
    if p.status == "archived":
        raise errors.invalid_state_transition("已归档项目不可评估剧本")
    script_version_id = payload.get("script_version_id")
    text = payload.get("text") or ""
    if not script_version_id:
        raise errors.invalid_request("script_version_id 必填")
    if not text.strip():
        raise errors.invalid_request("text 必填")
    sv = _get_script_version(db, script_version_id)
    if sv.project_id != project_id:
        raise errors.script_version_conflict("剧本版本不属于本项目")
    _check_text_hash(sv, text)
    # LLM 大纲分析作为基础数据注入（代码规则估算已移除，集数一律以 LLM 分析为准）
    settings_map = p.settings or {}
    try:
        estimate_data = analyze_script_outline(
            text,
            episode_duration_target=int(settings_map.get("episode_duration_target", 90)),
            max_episodes_per_batch=int(settings_map.get("max_episodes_per_batch") or get_settings().max_episodes_per_batch),
            settings=get_settings(),
        )
    except LLMError as e:
        raise errors.AppError(e.code, e.message, 502)
    # LLM 深度评估（短事务外）
    try:
        report = evaluate_script(
            text, estimate_data, p.settings or {},
            settings=get_settings(),
        )
    except LLMError as e:
        raise errors.AppError(e.code, e.message, 502)
    return {
        "script_version_id": sv.id,
        "estimate_data": estimate_data,
        "report": report,
    }


@router.post("/{project_id}/estimate", status_code=201)
def create_estimate(project_id: str, payload: EstimateCreate,
                    db: Session = Depends(get_db)) -> EstimateOut:
    from app.integrations.llm import LLMError
    p = _get_project(db, project_id)
    sv = _get_script_version(db, payload.script_version_id)
    if sv.project_id != project_id:
        raise errors.script_version_conflict("剧本版本不属于本项目")
    _check_text_hash(sv, payload.text)
    settings_map = p.settings or {}
    try:
        result = analyze_script_outline(
            payload.text,
            episode_duration_target=int(settings_map.get("episode_duration_target", 90)),
            max_episodes_per_batch=int(settings_map.get("max_episodes_per_batch") or get_settings().max_episodes_per_batch),
        )
    except LLMError as e:
        raise errors.AppError(e.code, e.message, 502)
    est = ScriptEstimate(
        id=ids.script_estimate_id(), script_version_id=sv.id,
        algorithm_version=result["algorithm_version"], result=result,
        user_confirmed=False, created_at=_now(),
    )
    db.add(est)
    p.estimated_at = _now()
    p.estimated_text_hash = sv.content_hash
    db.commit()
    return EstimateOut(
        estimate_id=est.id, script_version_id=sv.id,
        algorithm_version=result["algorithm_version"],
        char_count=result["char_count"], dialogue_char_estimate=result["dialogue_char_estimate"],
        estimated_total_duration=result["estimated_total_duration"],
        estimated_episodes=result["estimated_episodes"],
        episode_breakdown=result["episode_breakdown"],
        exceeds_batch_limit=result["exceeds_batch_limit"],
        suggestion=result["suggestion"], user_confirmed=False,
    )


@router.post("/{project_id}/estimates/{estimate_id}/confirm")
def confirm_estimate(project_id: str, estimate_id: str, payload: EstimateConfirm,
                     db: Session = Depends(get_db)) -> EstimateConfirmOut:
    _get_project(db, project_id)
    est = db.get(ScriptEstimate, estimate_id)
    if est is None:
        raise errors.estimate_not_found()
    if est.script_version_id != payload.script_version_id:
        raise errors.script_version_conflict("评估版本与确认的剧本版本不一致")
    # 已锁定的评估不可重复确认改集数（口径锁定）
    if est.locked_at is not None and est.total_episodes is not None:
        if payload.episode_count > est.total_episodes:
            raise errors.invalid_request(
                f"评估已锁定总集数 {est.total_episodes}，解析范围不可超出"
            )
    est.user_confirmed = True
    # 首次确认时锁定总集数快照：此后解析范围不可超出，保证多轮解析口径一致
    if est.total_episodes is None:
        est.total_episodes = payload.episode_count
        est.locked_at = _now()
    db.commit()
    return EstimateConfirmOut(
        estimate_id=est.id, user_confirmed=True,
        episode_start=payload.episode_start, episode_count=payload.episode_count,
        total_episodes=est.total_episodes, locked=True,
    )


@router.post("/{project_id}/script-agent", status_code=202)
def create_script_agent(project_id: str, payload: dict, db: Session = Depends(get_db)) -> dict:
    """剧本一体化分析（Agent）：评估+解析合并，集数由 Agent 决定，无需用户确认集数。

    - 入参与 parse 一致：script_version_id + text（hash 校验）
    - episode_start 可选（默认 1；后续批次继续分析时传入）
    - 首批自动解析，后续批次由前端『继续分析』推进
    """
    p = _get_project(db, project_id)
    if p.status == "archived":
        raise errors.invalid_state_transition("已归档项目不可分析剧本")
    script_version_id = payload.get("script_version_id")
    text = payload.get("text") or ""
    if not script_version_id:
        raise errors.invalid_request("script_version_id 必填")
    if not text.strip():
        raise errors.invalid_request("text 必填")
    sv = _get_script_version(db, script_version_id)
    if sv.project_id != project_id:
        raise errors.script_version_conflict("剧本版本不属于本项目")
    _check_text_hash(sv, text)
    # 输入预算预检（分级放行）：同 create_parse，单集放不下才拒绝，
    # 仅整本超预算的剧本放行并由分段大纲处理
    from app.integrations.token_estimate import precheck_input_budget
    _pre = precheck_input_budget(text, settings=get_settings(), allow_segmented=True)
    if not _pre["ok"]:
        raise errors.AppError(_pre["code"], _pre["message"], 400)
    episode_start = int(payload.get("episode_start") or 1)
    if episode_start < 1:
        raise errors.invalid_request("episode_start 不得小于 1")
    force = bool(payload.get("force"))
    # ---- 重新解析的前置动作：先终止本项目在途的解析任务 ----
    # 需求：「如果是解析中的状态先终止解析然后重新解析」。
    # 为什么必须在后端做：前端虽然会先调 cancel 再发起，但用户连点、多标签页、
    # 刷新后重提都能绕过前端；而 worker 是单线程串行，残留的 queued 任务会在
    # 新任务之后再跑一遍，白白多烧一轮 LLM token，解析页还会显示成
    # 「排队中」让用户以为按钮没生效。
    # 只清理 script_agent/parse，不碰其他类型任务。
    if force:
        from app.services import job_cancel

        stale = (
            db.query(Job)
            .filter(
                Job.project_id == project_id,
                Job.job_type.in_(("script_agent", "parse")),
                Job.status.in_(("queued", "running")),
            )
            .all()
        )
        for j in stale:
            was_running = j.status == "running"
            j.status = "cancelled"
            j.finished_at = _now()
            db.add(JobEvent(job_id=j.id, event_type="job.cancelled",
                            payload={"reason": "superseded_by_reparse"},
                            created_at=_now()))
            if was_running:
                # 线程正阻塞在 socket read 上，必须置信号 + 掐断连接
                job_cancel.request(j.id)
        if stale:
            db.commit()
    # 幂等拦截（2026-10-28）：剧本未变化（同 script_version_id）且同 episode_start 已有成功的
    # script_agent 任务时，直接复用已有结果，不创建新任务、不重复调用 LLM。
    # 剧本 hash 变化会生成新 script_version_id，自然走重新分析；force=true 可强制重析。
    if not force:
        existing = (
            db.query(Job)
            .filter(
                Job.project_id == project_id,
                Job.job_type == "script_agent",
                Job.status == "succeeded",
            )
            .order_by(Job.created_at.desc())
            .all()
        )
        for j in existing:
            jp = j.params or {}
            if jp.get("script_version_id") == sv.id and int(jp.get("episode_start") or 1) == episode_start:
                return {
                    "job_id": j.id,
                    "status": j.status,
                    "idempotent_reuse": True,
                    "message": "剧本未变化且该批次已成功分析，已复用已有结果（如需重新分析请传 force=true）",
                }
    job = Job(
        id=ids.job_id(), project_id=project_id, job_type="script_agent",
        params={
            "script_version_id": sv.id,
            "episode_start": episode_start,
            # 建任务时的预检结论：full=整本送大纲，segmented=按集分窗口
            "outline_mode": _pre["outline_mode"],
            # force 必须落进 params：执行器内部还有一层幂等防御（同版本同
            # episode_start 已成功则复用旧结果），它读的是 params 而不是
            # 请求体。只在上面的 API 检查里跳过复用是不够的 —— 实测
            # 「重新解析」2 秒就 succeeded 并带回 idempotent_reuse=True，
            # 用户拿到的还是上次那份旧结果。
            "force": bool(payload.get("force")),
        },
        status="queued", created_at=_now(),
    )
    db.add(job)
    _activate_if_draft(db, p)
    db.commit()
    return {"job_id": job.id, "status": job.status}


@router.get("/{project_id}/script-agent/status")
def get_script_agent_status(project_id: str, db: Session = Depends(get_db)) -> dict:
    """Agent 分析状态：最近一个 script_agent 任务 + 集级记录 + 口径信息。

    任务选取顺序：**活跃任务优先**（running/queued），其次才是最近结束的任务。

    为什么不能只按 created_at 取最新：连续点两次「开始解析」会留下
    一个 running + 一个 queued；queued 的 created_at 更晚，按时间排序会返回它，
    前端于是把正在跑的任务显示成「任务排队中」，耗时、阶段、实时输出全部指向
    一个还没开始的任务 —— 实测就是这个表现（running 任务在库里正常输出，
    页面却显示排队中、耗时停在别的任务上）。
    """
    _get_project(db, project_id)
    base = db.query(Job).filter(
        Job.project_id == project_id, Job.job_type == "script_agent"
    )
    # 1. 正在执行的任务最优先（用户最需要看到它）
    job = (
        base.filter(Job.status == "running")
        .order_by(Job.started_at.desc())
        .first()
    )
    # 2. 其次排队中（最老的排队任务才是下一个要跑的）
    if job is None:
        job = base.filter(Job.status == "queued").order_by(Job.created_at.asc()).first()
    # 3. 都没有则取最近结束的任务（展示成功/失败结果）
    if job is None:
        job = base.order_by(Job.created_at.desc()).first()
    records = (
        db.query(EpisodeParseRecord)
        .filter(EpisodeParseRecord.project_id == project_id,
                EpisodeParseRecord.asset_type == "all")
        .order_by(EpisodeParseRecord.episode_no)
        .all()
    )
    # 口径：最新 candidate/succeeded 解析版本
    pv = (
        db.query(ParseVersion)
        .filter(ParseVersion.project_id == project_id)
        .order_by(ParseVersion.version.desc())
        .first()
    )
    # 未落库批次：本版本下已成功、但其集级范围尚未应用到实体表的任务。
    #
    # 为什么需要这个字段（实测事故 prj_9db2e016b337「海风与夏日」）：
    # 首批解析成功后前端自动确认，ParseVersion 变成 current；之后用户点「继续分析」
    # 解析第 2 集，任务复用同一个 ParseVersion（_find_or_create_parse_version 兼容
    # current）。但前端自动确认的判据是 parse_version_status === 'candidate'，
    # 此时已是 current —— 于是第 2 集的 11 个分镜永远留在 job.result 里，
    # 从未经过 apply_parse_result 落库：库中 0 条第 2 集镜头，而 job.result 明明有 11 条。
    # 用户看到「第 2 集 11 个分镜」，去分镜图页却只有第 1 集，且没有任何报错。
    #
    # 判据不能只看 pv.status：current 是「已确认过一次」，不代表「后续批次已落库」。
    # 这里用集级记录的状态做事实判断——记录里有 succeeded 的集，但该集的镜头在库里
    # 查不到，即说明存在未落库批次。宁可多提示一次，也不能静默丢数据。
    from app.models import Character as _Character, Prop as _Prop, Scene as _Scene, Shot as _Shot
    _scene_ids = [
        row[0] for row in db.query(_Scene.id).filter(
            _Scene.project_id == project_id).all()
    ]
    _ep_with_shots: set[int] = set()
    if _scene_ids:
        for row in db.query(_Shot.episode).filter(
                _Shot.scene_id.in_(_scene_ids)).distinct().all():
            _ep_with_shots.add(int(row[0]))
    pending_persist_episodes: list[int] = []
    if pv is not None:
        _ok_eps = sorted({
            r.episode_no for r in records
            if r.status == "succeeded" and r.parse_version_id == pv.id
        })
        if _ok_eps:
            pending_persist_episodes = [ep for ep in _ok_eps if ep not in _ep_with_shots]
    # 连续集单集项目：一集一个 Project，总集数固定为 1。
    # 历史解析版本 / 历史任务结果可能残留 total_episodes=3、has_more=True 的旧口径，
    # 若不纠正，前端会自动确认被 has_more 挡住，页面永久停在「正在写入结果」。
    scope_total_episodes = pv.total_episodes if pv else None
    if scope_total_episodes is not None and scope_total_episodes != 1:
        from app.models import SeriesEpisode

        is_series_single = (
            db.query(SeriesEpisode.id)
            .filter(
                SeriesEpisode.project_id == project_id,
                SeriesEpisode.project_episode_no == 1,
            )
            .first()
            is not None
        )
        if is_series_single:
            scope_total_episodes = 1
    job_result = dict(job.result) if job is not None and isinstance(job.result, dict) else None
    if job_result is not None and scope_total_episodes is not None:
        _next_start = job_result.get("next_episode_start")
        _has_more = bool(job_result.get("has_more")) and (
            _next_start is not None and int(_next_start) <= scope_total_episodes
        )
        job_result["total_episodes"] = scope_total_episodes
        job_result["has_more"] = _has_more
        if not _has_more:
            job_result["next_episode_start"] = None
    # 落库事实（实体表计数）：前端「解析完成」与「去资产库/去分镜图」
    # 的唯一判据。集级记录 succeeded 只说明**模型产出了结果**，实体写入是
    # 随后的独立步骤 —— 两者之间有窗口期（实测 prj_a9058216747f：12:40:41
    # 记录 succeeded，12:40:42 才写出角色，12:40:56 才确认版本）。
    # 只看记录就会让页面在实体还没落库时宣布完成，用户点去分镜图看到空白。
    persisted = {
        "scenes": len(_scene_ids),
        "characters": db.query(_Character).filter(
            _Character.project_id == project_id).count(),
        "props": db.query(_Prop).filter(_Prop.project_id == project_id).count(),
        "shots": (
            db.query(_Shot).filter(_Shot.scene_id.in_(_scene_ids)).count()
            if _scene_ids else 0
        ),
        "episodes_with_shots": sorted(_ep_with_shots),
    }
    # 防御性纠正：任务已不在运行，但集级记录仍是 running —— 这是中断残留。
    # 取消（cancelled）、worker 被 SIGKILL、进程重启都会留下这种孤儿记录，
    # 前端据此把该集渲染成「进行中」，于是出现「待解析 0/1 集完成」却
    # 显示第 1 集「进行中」的矛盾界面（截图实测）。
    # 没有活跃任务时，running 记录一律纠正为 failed（中断），并落库，
    # 避免每次请求都做同样的判断。
    _job_active = job is not None and job.status in ("running", "queued")
    if not _job_active:
        _orphans = [r for r in records if r.status == "running"]
        for _r in _orphans:
            _r.status = "failed"
            if not _r.error_msg:
                _r.error_msg = "任务已中断（被取消或执行进程退出），本集未完成解析"
        if _orphans:
            db.commit()
    out = {
        "job": {
            "id": job.id, "status": job.status,
            "error_code": job.error_code, "error_msg": job.error_msg,
            "result": job_result if job_result is not None else (job.result if job else None),
        } if job else None,
        "scope": {
            "total_episodes": scope_total_episodes,
            "script_hash": pv.script_hash if pv else None,
            "parse_version_id": pv.id if pv else None,
            "parse_version_status": pv.status if pv else None,
            # 已解析成功但尚未落库的集：前端据此再次触发确认（见上方长注释）
            "pending_persist_episodes": pending_persist_episodes,
            # 实体表落库计数：前端用它判定「解析完成」是否真的可进入下一步
            "persisted": persisted,
        },
        "records": [
            {
                "episode_no": r.episode_no,
                "status": r.status,
                "asset_count": r.asset_count,
                "error_msg": r.error_msg,
            }
            for r in records
        ],
    }
    return out


@router.post("/{project_id}/parse", status_code=202)
def create_parse(project_id: str, payload: ParseCreate,
                 db: Session = Depends(get_db)) -> ParseJobOut:
    p = _get_project(db, project_id)
    if p.status == "archived":
        raise errors.invalid_state_transition("已归档项目不可解析")
    sv = _get_script_version(db, payload.script_version_id)
    if sv.project_id != project_id:
        raise errors.script_version_conflict("剧本版本不属于本项目")
    _check_text_hash(sv, payload.text)
    # 输入预算预检（分级放行）：
    # - 单集正文都放不下 → 建任务前直接 400（任何切分都救不回来，避免
    #   用户看到一个「排队 → 失败」的无效任务）
    # - 仅整本超预算、单集放得下 → 放行，由分段大纲按集切窗口处理
    from app.integrations.token_estimate import precheck_input_budget
    _pre = precheck_input_budget(payload.text, settings=get_settings(), allow_segmented=True)
    if not _pre["ok"]:
        raise errors.AppError(_pre["code"], _pre["message"], 400)
    # 解析区间归一化：episode_count/episode_end 可选（LLM parser 自主分析集数）
    # 未提供时默认从第1集开始，episode_count 传 None 由 parser 自行确定
    if payload.episode_count is not None and payload.episode_end is not None:
        raise errors.invalid_request("episode_count 与 episode_end 只能提供其一")
    if payload.episode_end is not None:
        if payload.episode_end < payload.episode_start:
            raise errors.invalid_request("episode_end 不得小于 episode_start")
        episode_count = payload.episode_end - payload.episode_start + 1
    else:
        episode_count = payload.episode_count
    job = Job(
        id=ids.job_id(), project_id=project_id, job_type="script_agent",
        params={
            "script_version_id": sv.id,
            "episode_start": payload.episode_start,
            "episode_count": episode_count,
            # 建任务时的预检结论：full=整本送大纲，segmented=按集分窗口
            "outline_mode": _pre["outline_mode"],
        },
        status="queued", created_at=_now(),
    )
    db.add(job)
    _activate_if_draft(db, p)
    db.commit()
    return ParseJobOut(job_id=job.id, status=job.status)


@router.get("/{project_id}/parse/status")
def get_parse_status(project_id: str, db: Session = Depends(get_db)) -> ParseStatusOut:
    """集级解析状态查询：返回各集解析记录，供前端集数网格视图渲染。"""
    _get_project(db, project_id)
    # 锁定的总集数：仅从 ParseVersion 获取（LLM parser 自主分析集数后回写）
    pv_scope = (
        db.query(ParseVersion)
        .filter(ParseVersion.project_id == project_id, ParseVersion.total_episodes.isnot(None))
        .order_by(ParseVersion.version.desc())
        .first()
    )
    total_episodes = pv_scope.total_episodes if pv_scope is not None else None
    # 连续集单集项目：一集一个 Project，总集数固定为 1。
    # 历史解析版本可能残留 total_episodes=3（按剧本自带集标记拆分），读取时纠正。
    if total_episodes is not None and total_episodes != 1:
        from app.models import SeriesEpisode

        is_series_single = (
            db.query(SeriesEpisode.id)
            .filter(
                SeriesEpisode.project_id == project_id,
                SeriesEpisode.project_episode_no == 1,
            )
            .first()
            is not None
        )
        if is_series_single:
            total_episodes = 1
    records = (
        db.query(EpisodeParseRecord)
        .filter(EpisodeParseRecord.project_id == project_id)
        .order_by(EpisodeParseRecord.episode_no, EpisodeParseRecord.asset_type)
        .all()
    )
    return ParseStatusOut(
        total_episodes=total_episodes,
        records=[
            EpisodeParseStatusItem(
                episode_no=r.episode_no, asset_type=r.asset_type, status=r.status,
                attempt_count=r.attempt_count or 0, error_msg=r.error_msg,
                asset_count=r.asset_count, parse_version_id=r.parse_version_id,
                updated_at=r.updated_at,
            )
            for r in records
        ],
    )


@router.post("/{project_id}/parse/retry", status_code=202)
def retry_parse(project_id: str, db: Session = Depends(get_db)) -> ParseRetryOut:
    """重试失败的集级解析记录：仅 failed 状态的集重新入队，成功/进行中的不动。"""
    p = _get_project(db, project_id)
    if p.status == "archived":
        raise errors.invalid_state_transition("已归档项目不可解析")
    failed = (
        db.query(EpisodeParseRecord)
        .filter(
            EpisodeParseRecord.project_id == project_id,
            EpisodeParseRecord.status == "failed",
        )
        .order_by(EpisodeParseRecord.episode_no)
        .all()
    )
    if not failed:
        raise errors.invalid_request("没有失败的解析记录可重试")
    # 失败集去重，每集独立创建 script_agent 重试任务，避免合并区间覆盖成功集
    episodes = sorted({r.episode_no for r in failed})
    sv = db.get(ScriptVersion, p.current_script_version_id) if p.current_script_version_id else None
    if sv is None:
        raise errors.script_version_not_found()
    job_ids: list[str] = []
    for ep in episodes:
        job = Job(
            id=ids.job_id(), project_id=project_id, job_type="script_agent",
            params={
                "script_version_id": sv.id,
                "episode_start": ep,
                "episode_count": 1,
                "retry": True,
                "retry_episodes": [ep],
            },
            status="queued", created_at=_now(),
        )
        db.add(job)
        job_ids.append(job.id)
    db.commit()
    return ParseRetryOut(job_id=job_ids[0] if job_ids else "", retried_episodes=episodes)


def _aggregate_job_results(target_results: list[dict]) -> dict:
    """聚合多个批次的 job.result 为单一评估输入。"""
    if not target_results:
        return {}
    if len(target_results) == 1:
        return target_results[0]

    all_scenes: list = []
    all_chars: list = []
    all_episodes: list = []
    all_warnings: list = []
    all_issues: list = []
    all_problems: list = []
    merged_coverage: dict = {}
    rejected = False
    failed_ranges: list = []

    for r in target_results:
        all_scenes.extend(r.get("scenes") or [])
        all_chars.extend(r.get("characters") or [])
        all_episodes.extend(r.get("episodes") or [])
        all_warnings.extend(r.get("parse_warnings") or [])
        all_issues.extend(r.get("review_issues") or [])
        all_problems.extend(r.get("problems") or [])
        if r.get("rejected"):
            rejected = True
        for fr in (r.get("failed_ranges") or []):
            if fr not in failed_ranges:
                failed_ranges.append(fr)
        cov = r.get("coverage") or {}
        for k, v in cov.items():
            if isinstance(v, dict):
                existing = merged_coverage.setdefault(k, {})
                for sub_k, sub_v in v.items():
                    if isinstance(sub_v, (int, float)):
                        existing[sub_k] = max(existing.get(sub_k, 0), sub_v)
                    elif isinstance(sub_v, list):
                        existing_list = existing.setdefault(sub_k, [])
                        for item in sub_v:
                            if item not in existing_list:
                                existing_list.append(item)
                    else:
                        existing[sub_k] = sub_v

    aggregated = dict(target_results[0])
    aggregated["scenes"] = all_scenes
    aggregated["characters"] = all_chars
    aggregated["episodes"] = all_episodes
    aggregated["parse_warnings"] = all_warnings
    aggregated["review_issues"] = all_issues
    aggregated["problems"] = all_problems
    aggregated["rejected"] = rejected
    aggregated["failed_ranges"] = failed_ranges
    aggregated["coverage"] = merged_coverage
    return aggregated


_PARSE_CONFIRM_LOCK = threading.Lock()


@router.post("/{project_id}/parse-versions/{parse_version_id}/confirm")
def confirm_parse_version(project_id: str, parse_version_id: str, payload: ParseVersionConfirm,
                          db: Session = Depends(get_db)) -> ParseVersionOut:
    # 解析确认会做场景板 LLM 编译与级联落库，耗时较长；多标签页/自动确认可能
    # 并发触发同一项目的确认，串行化避免并发插入实体触发唯一约束冲突与半落库。
    with _PARSE_CONFIRM_LOCK:
        return _confirm_parse_version_locked(project_id, parse_version_id, payload, db)


def _confirm_parse_version_locked(project_id: str, parse_version_id: str,
                                  payload: ParseVersionConfirm,
                                  db: Session) -> ParseVersionOut:
    p = _get_project(db, project_id)
    pv = db.get(ParseVersion, parse_version_id)
    if pv is None or pv.project_id != project_id:
        raise errors.parse_version_not_found()
    if pv.status == "candidate":
        pass
    elif pv.status == "current":
        # script-agent 多批次：首批确认后版本为 current，后续批次复用同一版本做增量确认；
        # 仅当存在该版本的 script_agent 成功任务时允许，普通 parse 流程的重复确认仍拒绝
        _agent_jobs = (
            db.query(Job)
            .filter(Job.project_id == project_id,
                    Job.job_type == "script_agent",
                    Job.status == "succeeded")
            .all()
        )
        if not any((j.result or {}).get("parse_version_id") == pv.id for j in _agent_jobs):
            raise errors.parse_version_conflict("仅候选状态的解析版本可确认")
    else:
        raise errors.parse_version_conflict("仅候选状态的解析版本可确认")
    # 乐观锁：请求携带的当前版本须与实际一致
    if (payload.current_parse_version_id or None) != (p.current_parse_version_id or None):
        raise errors.parse_version_conflict()
    # 找到产生该候选版本的解析任务（parse 或 script_agent），取其 result 做级联落库；
    # script-agent 多批次共用同一 ParseVersion，须按 episode_start 升序逐批应用
    parse_jobs = (
        db.query(Job)
        .filter(Job.project_id == project_id,
                Job.job_type.in_(["parse", "script_agent"]),
                Job.status == "succeeded")
        .order_by(Job.finished_at.desc())
        .all()
    )
    # 应用顺序：(episode_start, finished_at) 升序——同集数范围时只应用最后一次解析结果，
    # 避免重试任务被全部回放导致重复建场景/镜头
    from app.services.script_parse import latest_results_per_range

    raw_results = [
        (j.result, j.finished_at.isoformat() if j.finished_at else "")
        for j in parse_jobs if (j.result or {}).get("parse_version_id") == pv.id
    ]
    target_results = latest_results_per_range(raw_results)
    if not target_results:
        # 没有任何「已成功且属于本版本」的解析结果可应用时，绝不能把版本置为 current。
        #
        # 实测事故：前端在任务还在 running 时（job.result 仍为 None）就触发了确认，
        # 这里 parse_jobs 过滤 status=="succeeded" 得到空列表，apply_parse_result 一次都没执行，
        # 但下面照样把 pv.status 写成 current —— 结果解析版本显示「已完成」，
        # 场景/角色/道具三张表全是 0，分镜却是 26 条（另一条链路的残留），
        # 页面出现「解析成功但没有场景/角色」的自相矛盾状态。
        # 明确报错，让调用方等任务真正结束再确认。
        raise errors.parse_version_conflict(
            "该解析版本还没有可应用的成功结果（解析任务可能仍在执行），请等待任务结束后重试"
        )
    # 生产准入评估：综合批次完整性/覆盖率/哈希/校验/数据完整性判定。
    # 必须先于 apply_parse_result 评估，否则 BLOCKED 时实体/镜头已被部分写入，
    # 出现「确认失败但库里已有数据」的半落库状态。
    sv = db.get(ScriptVersion, pv.script_version_id) if pv.script_version_id else None
    script_hash_current = sv.content_hash if sv else None
    aggregated_result = _aggregate_job_results(target_results) if target_results else {}
    # 独立完整性列（Schema 迁移后的权威来源）；旧数据为 None 时由 diff_summary 兜底
    completion_cols = {
        "completion_status": pv.completion_status,
        "expected_episodes": pv.expected_episodes,
        "parsed_episodes": pv.parsed_episodes,
        "successful_batches": pv.successful_batches,
        "failed_batches": pv.failed_batches,
        "coverage_status": pv.coverage_status,
    }
    gate = evaluate_parse_gate(
        job_result=aggregated_result,
        parse_version_diff_summary=pv.diff_summary,
        script_hash_current=script_hash_current,
        script_hash_parse=pv.script_hash,
        parse_version_completion=completion_cols,
    )
    if gate.blocked:
        blocker_msgs = "; ".join(
            i.message for i in gate.items if i.severity == "blocker"
        )
        raise errors.parse_version_conflict(
            f"解析结果未通过生产准入检查（BLOCKED）: {blocker_msgs}"
        )
    from app.models import Scene as SceneModel
    from app.services.script_parse import apply_parse_result

    current_scene_ids = [
        row[0] for row in db.query(SceneModel.id).filter(SceneModel.project_id == project_id).all()
    ]
    for target_result in target_results:
        apply_parse_result(
            db, p, target_result,
            episode_start=int(target_result.get("episode_start") or 1),
            episode_count=int(target_result.get("episode_count") or 1),
            current_scene_ids=current_scene_ids,
        )

    # 旧版本标记 superseded
    old_id = p.current_parse_version_id
    if old_id:
        old = db.get(ParseVersion, old_id)
        if old is not None and old.status == "current":
            old.status = "superseded"
    pv.status = "current"
    pv.confirmed_at = _now()
    p.current_parse_version_id = pv.id
    db.commit()

    # 连续集：解析确认（实体与镜头已落库）后，先绑定系列实体表（标准名+别名），
    # 再按同名/别名把公共素材引入本集项目。失败只影响本次引入，不影响解析确认结果。
    try:
        from app.services.series import library_service

        library_service.bind_series_entities(db, project_id)
        library_service.import_matches_for_project(db, project_id)
    except Exception:  # noqa: BLE001
        import logging

        logging.getLogger(__name__).exception(
            "series library auto import failed: %s", project_id
        )
    return ParseVersionOut(
        parse_version_id=pv.id, version=pv.version, status=pv.status, diff_summary=pv.diff_summary,
        gate=gate.to_dict() if (gate and gate.needs_review) else None,
    )


@router.get("/{project_id}/script-reports", status_code=200)
def get_script_reports(project_id: str, db: Session = Depends(get_db)) -> dict:
    """P1-九：三份独立报告只读聚合接口。

    返回 quality_report（剧本质量）/ integrity_report（解析完整性）/ feasibility_report（制作可行性）。
    每份报告含 status（passed/partial/failed/skipped）、summary、items。
    不需重新调 LLM，从已落库的最新数据中读取。
    """
    from app.services.report_bundle import to_reports_dict
    from app.services.parse_gate import evaluate_parse_gate

    p = _get_project(db, project_id)
    if p.status == "archived":
        raise errors.invalid_state_transition("已归档项目不可查看报告")

    # 1. 评估结果：优先从最新 succeeded parse job 中取，其次回退 ScriptEstimate
    evaluation = None
    latest_job = (
        db.query(Job)
        .filter(Job.project_id == project_id, Job.job_type == "script_agent",
                Job.status == "succeeded")
        .order_by(Job.finished_at.desc())
        .first()
    )
    if latest_job and isinstance(latest_job.result, dict):
        evaluation = latest_job.result.get("evaluation")

    # 2. 覆盖率：同样从 job.result 中取
    coverage_report = None
    if latest_job and isinstance(latest_job.result, dict):
        coverage_report = latest_job.result.get("coverage")

    # 3. ParseVersion 元信息（批次统计 + Gate）
    parse_version_meta = None
    gate_result = None
    pv = db.get(ParseVersion, p.current_parse_version_id) if p.current_parse_version_id else None
    if pv:
        parse_version_meta = {
            "completion_status": pv.completion_status,
            "expected_episodes": pv.expected_episodes,
            "parsed_episodes": pv.parsed_episodes,
            "successful_batches": pv.successful_batches,
            "failed_batches": pv.failed_batches,
        }
        # Gate 准入（读取最新脚本哈希校验）
        sv = db.get(ScriptVersion, p.current_script_version_id) if p.current_script_version_id else None
        script_hash_current = sv.content_hash if sv else None
        gate = evaluate_parse_gate(
            job_result=(latest_job.result if latest_job else None),
            parse_version_diff_summary=pv.diff_summary,
            script_hash_current=script_hash_current,
            script_hash_parse=pv.script_hash,
            parse_version_completion={
                "completion_status": pv.completion_status,
                "expected_episodes": pv.expected_episodes,
                "parsed_episodes": pv.parsed_episodes,
                "successful_batches": pv.successful_batches,
                "failed_batches": pv.failed_batches,
                "coverage_status": pv.coverage_status,
            } if pv else None,
        )
        gate_result = gate._asdict() if hasattr(gate, '_asdict') else gate.to_dict() if hasattr(gate, 'to_dict') else None

    reports = to_reports_dict(evaluation, coverage_report, parse_version_meta, gate_result)
    return {
        "project_id": project_id,
        "reports": reports,
    }
