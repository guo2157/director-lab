"""用户逐集剧本提交服务（V3）。

业务事实（对应 docs/series/10-user-script-refactor-audit.md）：
- 剧本由用户创作并逐集提供，AI 不创作、不续写、不改写。
- 用户原文是唯一事实来源：本服务只**保存**原文，绝不生成或改写正文。
- 系列层 `SeriesScriptVersion` 与 Project 层 `ScriptVersion` 必须在**同一事务**
  内写入完全一致的正文，并记录 `project_script_version_id` 映射；
  两边 `content_hash` 不一致时禁止排解析任务。

纪律：
1. 幂等：同一 `client_request_id` 重复提交返回同一结果，不重复建 Project / 版本。
2. 不覆盖历史版本：每次提交都新建版本，旧版本标记 `analysis_status=stale`。
3. 建立 Project 只在「该集第一次提交剧本」时发生；历史已绑定则复用。
4. 不修改任何正式剧情状态（story_events / snapshots / state_version）。
5. 超模型预算时**先预检再让用户决定**：本服务不静默拆分、不静默丢弃正文。
"""
import hashlib
import re
from datetime import datetime
from typing import Any

from sqlalchemy import func
from sqlalchemy.orm import Session

from app.models import (
    Project,
    ScriptVersion,
    Series,
    SeriesEpisode,
    SeriesScriptSplit,
    SeriesScriptVersion,
)
from app.models import ids
from app.services import errors

from . import continue_service

# 与 Project 剧本版本端点（ScriptVersionCreate.text）保持一致的单集正文上限
MAX_SCRIPT_CHARS = 50000
ANALYSIS_SCHEMA_VERSION = "series_analysis_v1"

# 拆分预检/落库共用：估算字符预算时预留的输出与提示词空间（只用 90%）
_SPLIT_SAFETY_RATIO = 0.9
# 拆分后每段至少这么多字符，否则视为「拆了也没意义」
_MIN_SEGMENT_CHARS = 500

_TITLE_LINE_RE = re.compile(r"^第\s*[0-9一二三四五六七八九十百千零〇两]+\s*集[\s：:·\-]*(.+)$")


def _now() -> datetime:
    return datetime.now().replace(microsecond=0)


def content_hash(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def ensure_project(db: Session, series: Series, episode: SeriesEpisode) -> Project:
    """复用既有 Project 或为该集建立真实生产项目（不造无生产意义的假 Project）。"""
    return continue_service.ensure_project(db, series, episode)


def find_by_client_request(
    db: Session, episode_id: str, client_request_id: str | None
) -> SeriesScriptVersion | None:
    if not client_request_id:
        return None
    return (
        db.query(SeriesScriptVersion)
        .filter(
            SeriesScriptVersion.episode_id == episode_id,
            SeriesScriptVersion.client_request_id == client_request_id,
        )
        .first()
    )


def current_user_script(db: Session, episode: SeriesEpisode) -> SeriesScriptVersion | None:
    """当前用户提交版本：优先 latest_received_script_version_id，其次最新 user_provided 版本。"""
    if episode.latest_received_script_version_id:
        row = db.get(SeriesScriptVersion, episode.latest_received_script_version_id)
        if row is not None:
            return row
    return (
        db.query(SeriesScriptVersion)
        .filter(
            SeriesScriptVersion.episode_id == episode.id,
            SeriesScriptVersion.source_kind == "user_provided",
        )
        .order_by(SeriesScriptVersion.version.desc())
        .first()
    )


def latest_script(db: Session, episode_id: str) -> SeriesScriptVersion | None:
    return (
        db.query(SeriesScriptVersion)
        .filter(SeriesScriptVersion.episode_id == episode_id)
        .order_by(SeriesScriptVersion.version.desc())
        .first()
    )


def _next_series_version(db: Session, episode_id: str) -> int:
    current = (
        db.query(func.max(SeriesScriptVersion.version))
        .filter(SeriesScriptVersion.episode_id == episode_id)
        .scalar()
    )
    return int(current or 0) + 1


def _next_project_version(db: Session, project_id: str) -> int:
    current = (
        db.query(func.max(ScriptVersion.version))
        .filter(ScriptVersion.project_id == project_id)
        .scalar()
    )
    return int(current or 0) + 1


def _mark_previous_analysis_stale(db: Session, episode_id: str, keep_id: str) -> None:
    """新版本到达：把旧版本的「分析产物」标记为过期，绝不改动已确认剧本状态。"""
    db.query(SeriesScriptVersion).filter(
        SeriesScriptVersion.episode_id == episode_id,
        SeriesScriptVersion.id != keep_id,
        SeriesScriptVersion.analysis_status.in_(("review", "analyzing", "not_analyzed")),
    ).update({SeriesScriptVersion.analysis_status: "stale"}, synchronize_session=False)


def submit_user_script(
    db: Session,
    *,
    series: Series,
    episode: SeriesEpisode,
    content: str,
    title: str | None = None,
    production_note: str | None = None,
    client_request_id: str | None = None,
    source_filename: str | None = None,
) -> dict[str, Any]:
    """保存一集用户剧本：返回版本映射与真实状态（不触发任何分析任务）。"""
    if series.status != "active":
        raise errors.series_archived()

    text = _normalize_text(content)
    if not text:
        raise errors.series_script_empty()
    if len(text) > MAX_SCRIPT_CHARS:
        raise errors.series_script_too_long(
            f"单集剧本正文不能超过 {MAX_SCRIPT_CHARS} 个字符（当前 {len(text)}）"
        )

    existing = find_by_client_request(db, episode.id, client_request_id)
    if existing is not None:
        return _submission_payload(db, episode, existing, reused=True)

    row = _write_script_version(
        db,
        series=series,
        episode=episode,
        text=text,
        title=title,
        production_note=production_note,
        client_request_id=client_request_id,
        source_filename=source_filename,
    )
    db.commit()
    db.refresh(row)
    return _submission_payload(db, episode, row, reused=False)


def _normalize_text(content: str | None) -> str:
    return (content or "").replace("\r\n", "\n").strip()


def _write_script_version(
    db: Session,
    *,
    series: Series,
    episode: SeriesEpisode,
    text: str,
    title: str | None = None,
    production_note: str | None = None,
    client_request_id: str | None = None,
    source_filename: str | None = None,
) -> SeriesScriptVersion:
    """只 flush 不 commit：调用方负责事务边界（单集提交 / 多集拆分共用）。"""
    project = ensure_project(db, series, episode)
    digest = content_hash(text)

    row = SeriesScriptVersion(
        id=ids.series_script_version_id(),
        episode_id=episode.id,
        version=_next_series_version(db, episode.id),
        content=text,
        synopsis=None,
        validation_result=None,
        continuity_result=None,
        status="draft",
        created_at=_now(),
        created_by="user",
        source_kind="user_provided",
        content_hash=digest,
        analysis_schema_version=ANALYSIS_SCHEMA_VERSION,
        analysis_status="not_analyzed",
        source_filename=source_filename,
        client_request_id=client_request_id,
    )
    db.add(row)
    db.flush()

    # 同一事务内写入 Project 层快照：直接插入新行，避免复用覆盖式端点
    # （该端点会 commit、会受解析锁稿限制，且无法保证与系列版本同事务）。
    project_version = ScriptVersion(
        id=ids.script_version_id(),
        project_id=project.id,
        version=_next_project_version(db, project.id),
        content_snapshot=text,
        content_hash=digest,
        created_at=_now(),
    )
    db.add(project_version)
    db.flush()

    # 落映射前再校验一次：两边 hash 必须一致，否则拒绝映射（宁可失败也不脏映射）
    if project_version.content_hash != row.content_hash:
        db.rollback()
        raise errors.series_script_hash_mismatch()

    row.project_script_version_id = project_version.id
    project.current_script_version_id = project_version.id

    _mark_previous_analysis_stale(db, episode.id, row.id)

    episode.script_current_version_id = row.id
    episode.latest_received_script_version_id = row.id
    episode.script_status = "draft"
    episode.narrative_status = "received"
    if title and title.strip():
        episode.title = title.strip()[:200]
    if production_note and production_note.strip() and not episode.synopsis:
        # 制作备注只作为制作约束，不参与改写正文
        episode.synopsis = production_note.strip()[:4000]
    episode.updated_at = _now()

    series.updated_at = _now()
    db.flush()
    return row


def _submission_payload(
    db: Session, episode: SeriesEpisode, row: SeriesScriptVersion, *, reused: bool
) -> dict[str, Any]:
    project_version = (
        db.get(ScriptVersion, row.project_script_version_id)
        if row.project_script_version_id
        else None
    )
    return {
        "episode_id": episode.id,
        "series_id": episode.series_id,
        "episode_number": episode.episode_number,
        "series_script_version_id": row.id,
        "series_script_version": row.version,
        "project_id": episode.project_id,
        "project_script_version_id": row.project_script_version_id,
        "content_hash": row.content_hash,
        "project_content_hash": project_version.content_hash if project_version else None,
        "source_kind": row.source_kind,
        "analysis_status": row.analysis_status,
        "narrative_status": episode.narrative_status,
        "script_status": episode.script_status,
        "reused": reused,
    }


def assert_mapping_consistent(db: Session, row: SeriesScriptVersion) -> ScriptVersion:
    """解析前置校验：系列版本必须映射到同文同 hash 的 Project 版本。"""
    if not row.project_script_version_id:
        raise errors.series_script_hash_mismatch(
            "该连续集剧本版本尚未映射到项目剧本版本（历史数据或提交失败），请重新提交本集剧本"
        )
    project_version = db.get(ScriptVersion, row.project_script_version_id)
    if project_version is None:
        raise errors.series_script_hash_mismatch("映射的项目剧本版本不存在，请重新提交本集剧本")
    expected = row.content_hash or content_hash(row.content or "")
    if project_version.content_hash != expected:
        raise errors.series_script_hash_mismatch(
            "连续集剧本与项目剧本正文哈希不一致，已阻止解析任务；请重新提交本集剧本"
        )
    if (project_version.content_snapshot or "") != (row.content or ""):
        raise errors.series_script_hash_mismatch(
            "连续集剧本与项目剧本正文内容不一致，已阻止解析任务；请重新提交本集剧本"
        )
    return project_version


# ---------------------------------------------------------------- 输入预算预检与自动拆分
#
# 口径（重要）：是否超限**不看字数**，只看 token 估算与当前模型预算
# （llm_context_window_tokens × llm_input_budget_ratio）。50000 字符只是上传硬帽，
# 与模型能不能读下这一集无关。字数只在提示文案里给用户对照。

# 单次自动拆分的最大集数：超过这个数说明用户该自己按剧情分集，而不是机械切片
MAX_AUTO_SPLIT_SEGMENTS = 30


def _settings():
    from app.core.config import get_settings

    return get_settings()


def chars_budget(settings: Any) -> int:
    """把 token 预算换算成「本集正文字符数」上限（预留 10% 给提示词与输出）。

    公开给小说切章服务复用（超长章节拆集建议与自动拆分同口径）。
    """
    from app.integrations.token_estimate import input_budget

    budget = input_budget(settings)
    if budget <= 0:
        return 0
    cjk = getattr(settings, "llm_cjk_token_factor", None)
    factor = 1.2 if cjk is None else float(cjk)
    if factor <= 0:
        factor = 1.2
    return max(_MIN_SEGMENT_CHARS, int(budget * _SPLIT_SAFETY_RATIO / factor))


# 兼容旧调用名
_chars_budget = chars_budget


def _title_hint(segment: str) -> str:
    """只从首行「第X集 xxx」里取标题，不从正文臆造标题。"""
    first = (segment or "").strip().split("\n", 1)[0].strip()
    m = _TITLE_LINE_RE.match(first)
    return m.group(1).strip()[:60] if m else ""


def _reusable_episode(db: Session, series: Series, episode_id: str | None) -> SeriesEpisode | None:
    """给「已存在的空剧集补剧本」时定位该集：拆分起点就是它自己，不算占用冲突。"""
    if not episode_id:
        return None
    row = db.get(SeriesEpisode, episode_id)
    if row is None or row.series_id != series.id:
        return None
    return row


def _split_by_budget(text: str, chars_budget: int, settings: Any) -> list[str]:
    """按预算切段：优先按场次/段落边界，切完再按 token 估算复核一次。"""
    from app.integrations.token_estimate import estimate_input_tokens, input_budget
    from app.services.script_chunker import split_text_by_blocks

    token_budget = input_budget(settings)
    segs = split_text_by_blocks(text, chars_budget)
    out: list[str] = []
    for seg in segs:
        tokens = estimate_input_tokens(seg, settings=settings)
        if tokens <= token_budget:
            out.append(seg)
            continue
        # 字符估算与 token 估算不一致（英文/数字多的段）时按比例收紧再切一次
        ratio = token_budget / tokens if tokens else 0.5
        smaller = max(_MIN_SEGMENT_CHARS, int(len(seg) * ratio * 0.9))
        if smaller >= len(seg):
            smaller = max(_MIN_SEGMENT_CHARS, len(seg) // 2)
        out.extend(split_text_by_blocks(seg, smaller))
    return [s for s in out if s.strip()]


def plan_split(
    text: str,
    *,
    settings: Any = None,
    segment_count: int | None = None,
) -> dict[str, Any]:
    """给出可执行的拆分方案（纯计算，不写库）。

    - ``segment_count`` 为空：按预算贪心切分，段数取最少（不硬凑集数）。
    - ``segment_count`` 指定：按段落边界均分成指定集数，再逐段校验预算；
      任一段仍超预算则返回 ``ok=False``，让用户加大集数，绝不硬塞。
    """
    from app.integrations.token_estimate import estimate_input_tokens, input_budget
    from app.services.script_chunker import fallback_split

    settings = settings or _settings()
    source = _normalize_text(text)
    token_budget = input_budget(settings)
    chars_budget = _chars_budget(settings)

    result: dict[str, Any] = {
        "ok": True,
        "code": None,
        "message": "",
        "chars": len(source),
        "estimated_tokens": estimate_input_tokens(source, settings=settings),
        "budget": token_budget,
        "segment_count": 0,
        "segments": [],
    }
    if not source:
        result.update({"ok": False, "code": "series_script_empty", "message": "剧本正文不能为空"})
        return result
    if token_budget <= 0:
        # 未配置窗口 = 关闭预检，单集直接保存
        return result
    if result["estimated_tokens"] <= token_budget and not segment_count:
        return result

    if segment_count:
        count = max(2, min(int(segment_count), MAX_AUTO_SPLIT_SEGMENTS))
        pieces = [c.text for c in fallback_split(source, count)]
    else:
        pieces = _split_by_budget(source, chars_budget, settings)
        if len(pieces) > MAX_AUTO_SPLIT_SEGMENTS:
            result.update({
                "ok": False,
                "code": "series_script_split_too_many",
                "message": (
                    f"按当前模型预算需要拆成 {len(pieces)} 集，超过单次自动拆分上限 "
                    f"{MAX_AUTO_SPLIT_SEGMENTS} 集；请先自行按剧情分集，或调大 "
                    "llm_context_window_tokens"
                ),
            })
            return result

    # 段落边界比请求的集数少时 fallback_split 会补空段：丢弃空段，不留空剧集
    pieces = [p for p in pieces if p.strip()]
    if len(pieces) <= 1:
        result.update({
            "ok": False,
            "code": "llm_input_too_long",
            "message": (
                f"正文约 {len(source)} 字 / 估算 {result['estimated_tokens']} token，"
                f"超过当前模型输入预算 {token_budget}，且没有可用的段落边界，请手动拆分"
            ),
        })
        return result

    segments: list[dict[str, Any]] = []
    over: list[int] = []
    for idx, piece in enumerate(pieces, start=1):
        tokens = estimate_input_tokens(piece, settings=settings)
        if tokens > token_budget:
            over.append(idx)
        segments.append({
            "index": idx,
            "chars": len(piece),
            "estimated_tokens": tokens,
            "title_hint": _title_hint(piece),
            "preview": piece[:120].replace("\n", " ").strip(),
        })

    result["segment_count"] = len(segments)
    result["segments"] = segments
    if over:
        result.update({
            "ok": False,
            "code": "llm_input_too_long",
            "message": (
                f"拆成 {len(segments)} 集后第 {'、'.join(str(i) for i in over)} 段仍超过输入预算 "
                f"{token_budget} token（最大段约 {max(s['estimated_tokens'] for s in segments)} "
                "token），请增加拆分集数或调大 llm_context_window_tokens"
            ),
        })
    elif len(segments) <= 1 and result["estimated_tokens"] > token_budget:
        # 兜底：切不动（正文没有可切的段落边界）
        result.update({
            "ok": False,
            "code": "llm_input_too_long",
            "message": (
                f"正文约 {len(source)} 字 / 估算 {result['estimated_tokens']} token，"
                f"超过当前模型输入预算 {token_budget}，且没有可用的段落边界，请手动拆分"
            ),
        })
    return result


def precheck_submission(
    db: Session,
    *,
    series: Series,
    content: str,
    episode_number: int | None = None,
    segment_count: int | None = None,
    episode_id: str | None = None,
) -> dict[str, Any]:
    """保存前预检：只读，不建剧集、不建版本、不排任务。"""
    from . import episode_service

    settings = _settings()
    source = _normalize_text(content)
    # 从已存在剧集补剧本时，起点就是该集自身（不算「后续集号被占用」）
    reuse = _reusable_episode(db, series, episode_id)
    start_number = int(
        reuse.episode_number
        if reuse is not None
        else (episode_number or episode_service.next_episode_number(db, series.id))
    )
    plan = plan_split(source, settings=settings, segment_count=segment_count)

    blockers: list[str] = []
    if plan["segment_count"] > 0:
        # 拆分需要连续的集号区间：后续集号已被占用时必须先让用户处理
        occupied = [
            row.episode_number
            for row in db.query(SeriesEpisode)
            .filter(
                SeriesEpisode.series_id == series.id,
                SeriesEpisode.episode_number >= start_number,
                SeriesEpisode.id != (reuse.id if reuse is not None else ""),
            )
            .order_by(SeriesEpisode.episode_number.asc())
            .all()
        ]
        if occupied:
            blockers.append(
                f"第 {'、'.join(str(n) for n in occupied[:5])} 集已存在剧集，"
                f"无法从第 {start_number} 集起自动拆分；请先调整集号或删除后续剧集"
            )

    return {
        "series_id": series.id,
        "start_episode_number": start_number,
        "end_episode_number": start_number + max(plan["segment_count"], 1) - 1,
        "ok": plan["ok"],
        "code": plan["code"],
        "message": plan["message"],
        "chars": plan["chars"],
        "estimated_tokens": plan["estimated_tokens"],
        "budget": plan["budget"],
        "needs_split": plan["segment_count"] > 1,
        "can_auto_split": bool(plan["ok"] and plan["segment_count"] > 1 and not blockers),
        "segment_count": plan["segment_count"],
        "segments": plan["segments"],
        "blockers": blockers,
        "note": "仅预检，未保存任何内容；是否拆分由用户确认",
    }


def split_and_submit(
    db: Session,
    *,
    series: Series,
    content: str,
    episode_number: int | None = None,
    segment_count: int | None = None,
    title: str | None = None,
    production_note: str | None = None,
    client_request_id: str | None = None,
    episode_id: str | None = None,
) -> dict[str, Any]:
    """把超预算的一集按服务端确定性切分落成多集（同一事务，全成或全不成）。

    纪律：
    1. 正文由服务端按 ``content`` 重新切分，**不信任**前端传的分段正文；
       用户能调整的只有集数（边界随之确定）。
    2. 起止集号必须整段空闲，否则拒绝，绝不覆盖已有剧集。
    3. 只把第一段标记为待分析，其余集等前序确认后再分析。
    4. 给已存在的空剧集补剧本时，该集直接承载第一段，不再重复建集。
    """
    from . import episode_service

    if series.status != "active":
        raise errors.series_archived()

    source = _normalize_text(content)
    if not source:
        raise errors.series_script_empty()
    if len(source) > MAX_SCRIPT_CHARS * MAX_AUTO_SPLIT_SEGMENTS:
        raise errors.series_script_too_long("剧本正文过长，请先自行分集后再提交")

    reuse = _reusable_episode(db, series, episode_id)
    start_number = int(
        reuse.episode_number
        if reuse is not None
        else (episode_number or episode_service.next_episode_number(db, series.id))
    )
    plan = plan_split(source, settings=_settings(), segment_count=segment_count)
    if not plan["ok"] or plan["segment_count"] <= 1:
        raise errors.series_script_split_conflict(
            plan["message"] or "当前正文无需拆分或拆分方案不可用，请直接按单集提交"
        )

    pieces = plan_pieces(source, segment_count)
    count = len(pieces)

    occupied = (
        db.query(SeriesEpisode)
        .filter(
            SeriesEpisode.series_id == series.id,
            SeriesEpisode.episode_number >= start_number,
            SeriesEpisode.id != (reuse.id if reuse is not None else ""),
        )
        .order_by(SeriesEpisode.episode_number.asc())
        .all()
    )
    if occupied:
        raise errors.series_script_split_conflict(
            f"第 {'、'.join(str(r.episode_number) for r in occupied[:5])} 集已存在剧集，"
            f"无法从第 {start_number} 集起自动拆分；请先调整集号或删除后续剧集"
        )

    created: list[dict[str, Any]] = []
    batch_id = ids.series_script_split_id()
    try:
        # 先落批次：整段原文原样留存，逐集正文由 split_index 与它对位
        db.add(
            SeriesScriptSplit(
                id=batch_id,
                series_id=series.id,
                start_episode_number=start_number,
                end_episode_number=start_number + count - 1,
                segment_count=count,
                source_text=source,
                source_content_hash=content_hash(source),
                source_chars=len(source),
                estimated_tokens=plan["estimated_tokens"],
                budget_tokens=plan["budget"],
                client_request_id=client_request_id,
                created_at=_now(),
                created_by="user",
            )
        )
        db.flush()

        for offset, piece in enumerate(pieces):
            number = start_number + offset
            episode = reuse if offset == 0 and reuse is not None else None
            if episode is None:
                episode = SeriesEpisode(
                    id=ids.series_episode_id(),
                    series_id=series.id,
                    episode_number=number,
                    title=(title.strip()[:200] if title and title.strip() else None)
                    or _title_hint(piece)
                    or f"第 {number} 集",
                    synopsis=None,
                    script_status="draft",
                    production_status="not_started",
                    continuity_status="not_checked",
                    mainline_id="main",
                )
                db.add(episode)
                db.flush()

            row = _write_script_version(
                db,
                series=series,
                episode=episode,
                text=piece,
                title=None,
                # 制作备注只挂在第一集，避免每集都继承同一条备注
                production_note=production_note if offset == 0 else None,
                client_request_id=f"{client_request_id}-{offset}" if client_request_id else None,
            )
            # 溯源：本集属于哪一批、是第几段（与 source_text 顺序对齐）
            episode.split_id = batch_id
            episode.split_index = offset + 1
            payload = _submission_payload(db, episode, row, reused=False)
            payload["split_id"] = batch_id
            payload["split_index"] = offset + 1
            created.append(payload)
        db.commit()
    except Exception:
        db.rollback()
        raise

    return {
        "series_id": series.id,
        "split": True,
        "split_id": batch_id,
        "segment_count": count,
        "start_episode_number": start_number,
        "end_episode_number": start_number + count - 1,
        "episodes": created,
        "first_episode_id": created[0]["episode_id"],
        "note": (
            f"已按段落边界拆成 {count} 集并保存原文；仅第 {start_number} 集开始分析，"
            "其余集等前序确认后再分析"
        ),
    }


def split_detail(db: Session, series: Series, split_id: str) -> dict[str, Any]:
    """拆分溯源详情：整段原文 + 各集对应关系（只读）。"""
    batch = db.get(SeriesScriptSplit, split_id)
    if batch is None or batch.series_id != series.id:
        raise errors.series_script_split_conflict("拆分记录不存在或不属于该连续集")

    episodes = (
        db.query(SeriesEpisode)
        .filter(
            SeriesEpisode.series_id == series.id,
            SeriesEpisode.split_id == split_id,
        )
        .order_by(SeriesEpisode.split_index.asc())
        .all()
    )
    return {
        "split_id": batch.id,
        "series_id": batch.series_id,
        "start_episode_number": batch.start_episode_number,
        "end_episode_number": batch.end_episode_number,
        "segment_count": batch.segment_count,
        "source_chars": batch.source_chars,
        "source_content_hash": batch.source_content_hash,
        "source_text": batch.source_text,
        "estimated_tokens": batch.estimated_tokens,
        "budget_tokens": batch.budget_tokens,
        "created_at": batch.created_at,
        "episodes": [
            {
                "episode_id": ep.id,
                "episode_number": ep.episode_number,
                "split_index": ep.split_index,
                "title": ep.title,
                "narrative_status": ep.narrative_status,
                "script_current_version_id": ep.script_current_version_id,
            }
            for ep in episodes
        ],
    }


def plan_pieces(text: str, requested_count: int | None) -> list[str]:
    """按预检同一口径再切一次，保证落库正文与预览完全一致。

    ``requested_count`` 为空时按预算贪心切分（段数由预算决定）；有值时按段落
    边界均分成指定集数，与 ``plan_split`` 的 ``segment_count`` 分支同源。
    """
    from app.services.script_chunker import fallback_split

    settings = _settings()
    source = _normalize_text(text)
    if requested_count:
        count = max(2, min(int(requested_count), MAX_AUTO_SPLIT_SEGMENTS))
        pieces = [c.text for c in fallback_split(source, count)]
    else:
        pieces = _split_by_budget(source, _chars_budget(settings), settings)
    # 与 plan_split 同口径：丢弃空段，保证预览段数与落库集数一致
    return [p for p in pieces if p.strip()]
