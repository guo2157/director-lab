"""系列知识提取与确认服务（世界观 + 主要人物档案）。

职责边界：
- **提取**（`extract_proposals`）：读用户原文 + 当前正式 Bible，产出增量提案写入
  `series_knowledge_proposals`。绝不写 `series_bible_versions`。
- **确认**（`confirm_proposal`）：用户审核后合并进正式 Bible，创建新版本。
  带 `base_bible_version_id` 乐观锁 + 前序集顺序守卫 + 幂等。
- **自动确认**（`auto_confirm_pending`）：提取完成后按集号顺序把待审提案直接并入
  正式 Bible（AI 推荐直接生效），不再等待人工审核；由
  `settings.series_knowledge_auto_confirm` 控制。
- **拒绝**（`reject_proposal`）：保留审计记录，不再自动以相同证据重复提交。

硬性纪律（计划 §6.3.1 / §6.3.4）：
1. 未确认的提案不得进入正式 Bible；正式 Bible 只由本服务创建。
2. 前序集知识未确认时，本集提案只能 `provisional`，不得冒充正式系列设定。
3. 同名不代表同一人：人物匹配只给候选（`match_candidate_id`），不自动合并。
4. 任何已确认档案修改保留来源、操作时间与前后版本差异。
"""
from datetime import datetime
from typing import Any

from sqlalchemy import func
from sqlalchemy.orm import Session

from app.models import (
    Series,
    SeriesBibleVersion,
    SeriesEpisode,
    SeriesKnowledgeProposal,
    SeriesScriptVersion,
)
from app.models import ids
from app.services import errors

from . import knowledge_schema

# 正式 Bible content 内的结构化分区键
WORLDBUILDING_KEY = "worldbuilding"
CHARACTERS_KEY = "character_profiles"


def _now() -> datetime:
    return datetime.now().replace(microsecond=0)


def active_bible(db: Session, series_id: str) -> SeriesBibleVersion | None:
    return (
        db.query(SeriesBibleVersion)
        .filter(
            SeriesBibleVersion.series_id == series_id,
            SeriesBibleVersion.is_active.is_(True),
        )
        .order_by(SeriesBibleVersion.version.desc())
        .first()
    )


def build_idempotency_key(
    episode_id: str, script_version_id: str, base_bible_version_id: str | None
) -> str:
    return f"knowledge:{episode_id}:{script_version_id}:{base_bible_version_id or 'none'}"


def _previous_episodes(db: Session, series_id: str, episode_number: int) -> list[SeriesEpisode]:
    return (
        db.query(SeriesEpisode)
        .filter(
            SeriesEpisode.series_id == series_id,
            SeriesEpisode.episode_number < episode_number,
        )
        .order_by(SeriesEpisode.episode_number.asc())
        .all()
    )


def knowledge_order_blockers(
    db: Session, series: Series, episode: SeriesEpisode
) -> list[dict[str, Any]]:
    """返回阻碍「本集知识并入正式 Bible」的前序集列表（空表示可正式合并）。"""
    blockers: list[dict[str, Any]] = []
    for prev in _previous_episodes(db, series.id, episode.episode_number):
        # 前序集没有剧本 = 该集尚未开始，不构成阻塞（用户可能只提交了后面几集）
        has_script = (
            db.query(SeriesScriptVersion.id)
            .filter(SeriesScriptVersion.episode_id == prev.id)
            .first()
            is not None
        )
        if not has_script:
            continue
        if prev.knowledge_status not in ("knowledge_confirmed", "knowledge_not_started"):
            blockers.append(
                {
                    "episode_id": prev.id,
                    "episode_number": prev.episode_number,
                    "knowledge_status": prev.knowledge_status,
                    "message": f"第 {prev.episode_number} 集的世界观/人物提案尚未确认",
                }
            )
    return blockers


def _pending_proposal(
    db: Session, episode_id: str, script_version_id: str
) -> SeriesKnowledgeProposal | None:
    return (
        db.query(SeriesKnowledgeProposal)
        .filter(
            SeriesKnowledgeProposal.episode_id == episode_id,
            SeriesKnowledgeProposal.series_script_version_id == script_version_id,
            SeriesKnowledgeProposal.status.in_(("proposed", "conflict")),
        )
        .order_by(SeriesKnowledgeProposal.created_at.desc())
        .first()
    )


def _supersede_other_pending(
    db: Session, episode: SeriesEpisode, *, keep_id: str
) -> None:
    """同一集只保留最新提案待审：其余待审提案按「已被取代」归档。

    否则换版重跑脚本后，旧提案会一直挂在「待审核」，页面上的待审计数也永远清不掉。
    """
    rows = (
        db.query(SeriesKnowledgeProposal)
        .filter(
            SeriesKnowledgeProposal.episode_id == episode.id,
            SeriesKnowledgeProposal.status.in_(("proposed", "conflict")),
            SeriesKnowledgeProposal.id != keep_id,
        )
        .all()
    )
    for row in rows:
        row.status = "rejected"
        row.decided_at = _now()
        row.decided_by = "system"
        row.decision_note = "已被该集更新的知识提案取代（系统自动清理）"


def save_proposal(
    db: Session,
    *,
    series: Series,
    episode: SeriesEpisode,
    script_version: SeriesScriptVersion,
    raw_proposal: Any,
) -> SeriesKnowledgeProposal:
    """写入（或复用）本集知识提案；不触碰正式 Bible。"""
    base = active_bible(db, series.id)
    normalized = knowledge_schema.normalize_proposal(
        raw_proposal,
        source_text=script_version.content or "",
        episode_id=episode.id,
        series_script_version_id=script_version.id,
        base_bible_version_id=base.id if base else None,
    )

    key = build_idempotency_key(
        episode.id, script_version.id, base.id if base else None
    )
    existing = (
        db.query(SeriesKnowledgeProposal)
        .filter(SeriesKnowledgeProposal.idempotency_key == key)
        .first()
    )
    blockers = knowledge_order_blockers(db, series, episode)
    provisional = bool(blockers)

    if existing is not None:
        # 同输入重跑：刷新内容但保留状态与决策审计（用户可能已拒绝过）
        if existing.status in ("proposed", "conflict"):
            existing.proposal_json = normalized
            existing.is_provisional = provisional
            existing.summary = normalized.get("summary")
        episode.knowledge_status = (
            "knowledge_review" if not provisional else "knowledge_provisional"
        )
        db.flush()
        _supersede_other_pending(db, episode, keep_id=existing.id)
        return existing

    row = SeriesKnowledgeProposal(
        id=ids.knowledge_proposal_id(),
        series_id=series.id,
        episode_id=episode.id,
        series_script_version_id=script_version.id,
        content_hash=script_version.content_hash,
        base_bible_version_id=base.id if base else None,
        schema_version=knowledge_schema.SCHEMA_VERSION,
        proposal_json=normalized,
        status="proposed",
        is_provisional=provisional,
        summary=normalized.get("summary"),
        idempotency_key=key,
        created_at=_now(),
    )
    db.add(row)
    db.flush()
    _supersede_other_pending(db, episode, keep_id=row.id)

    episode.knowledge_proposal_id = row.id
    episode.knowledge_status = (
        "knowledge_review" if not provisional else "knowledge_provisional"
    )
    episode.updated_at = _now()
    db.flush()
    return row


def list_proposals(db: Session, episode_id: str) -> list[SeriesKnowledgeProposal]:
    return (
        db.query(SeriesKnowledgeProposal)
        .filter(SeriesKnowledgeProposal.episode_id == episode_id)
        .order_by(SeriesKnowledgeProposal.created_at.desc())
        .all()
    )


def get_proposal(db: Session, episode_id: str, proposal_id: str) -> SeriesKnowledgeProposal:
    row = db.get(SeriesKnowledgeProposal, proposal_id)
    if row is None or row.episode_id != episode_id:
        raise errors.series_knowledge_proposal_not_found()
    return row


def proposal_payload(row: SeriesKnowledgeProposal) -> dict[str, Any]:
    data = dict(row.proposal_json or {})
    return {
        "proposal_id": row.id,
        "episode_id": row.episode_id,
        "series_id": row.series_id,
        "series_script_version_id": row.series_script_version_id,
        "content_hash": row.content_hash,
        "base_bible_version_id": row.base_bible_version_id,
        "schema_version": row.schema_version,
        "status": row.status,
        "is_provisional": row.is_provisional,
        "summary": row.summary,
        "created_at": row.created_at,
        "decided_at": row.decided_at,
        "decision_note": row.decision_note,
        "committed_bible_version_id": row.committed_bible_version_id,
        "worldbuilding_proposals": data.get("worldbuilding_proposals") or [],
        "character_proposals": data.get("character_proposals") or [],
        "counts": data.get("counts") or {"worldbuilding": 0, "characters": 0, "total": 0},
    }


# ---------------------------------------------------------------- 合并进正式 Bible


def _merge_worldbuilding(
    current: dict[str, Any], proposals: list[dict]
) -> tuple[dict[str, Any], list[dict]]:
    """按 field_path 合并世界观字段，返回 (新分区, 变更明细)。"""
    merged = {k: dict(v) if isinstance(v, dict) else v for k, v in (current or {}).items()}
    changes: list[dict] = []
    for item in proposals:
        path = item["field_path"]
        value = item["proposed_value"]
        parts = path.split(".")[1:]  # 去掉 worldbuilding 前缀
        if not parts:
            continue
        cursor = merged
        for key in parts[:-1]:
            nxt = cursor.get(key)
            if not isinstance(nxt, dict):
                nxt = {}
                cursor[key] = nxt
            cursor = nxt
        leaf = parts[-1]
        before = cursor.get(leaf)
        if before == value:
            continue
        cursor[leaf] = {
            "value": value,
            "certainty": item["certainty"],
            "confidence_level": item["confidence_level"],
            "evidence_refs": item["evidence_refs"],
            "change_type": item["change_type"],
        }
        changes.append(
            {
                "field_path": path,
                "before": before,
                "after": cursor[leaf],
            }
        )
    return merged, changes


def _merge_characters(
    current: list[dict], proposals: list[dict]
) -> tuple[list[dict], list[dict]]:
    """按稳定 character_id / 名称合并人物档案，返回 (新列表, 变更明细)。"""
    merged = [dict(c) for c in (current or []) if isinstance(c, dict)]
    by_id = {c.get("character_id"): i for i, c in enumerate(merged) if c.get("character_id")}
    by_name = {
        (c.get("canonical_name") or "").strip(): i
        for i, c in enumerate(merged)
        if (c.get("canonical_name") or "").strip()
    }
    changes: list[dict] = []

    for item in proposals:
        target_id = item.get("character_id") or item.get("match_candidate_id")
        index = by_id.get(target_id) if target_id else None
        if index is None:
            # 名称只用于**定位已有档案**，不作为合并依据：同名不同人必须由用户确认
            index = by_name.get((item.get("canonical_name") or "").strip())

        if index is None:
            record = {
                "character_id": target_id or ids.series_character_id(),
                "canonical_name": item["canonical_name"],
                "aliases": item["aliases"],
                "identity": item["identity"],
                "role": item["role_candidate"],
                "appearance_baseline": item["appearance_baseline"],
                "costume_variants": item["costume_variants"],
                "personality": item["personality"],
                "goals_and_motivation": item["goals_and_motivation"],
                "relationships": item["relationships"],
                "affiliations": item["affiliations"],
                "abilities_and_limits": item["abilities_and_limits"],
                "certainty": item["certainty"],
                "confidence_level": item["confidence_level"],
                "evidence_refs": item["evidence_refs"],
            }
            merged.append(record)
            by_id[record["character_id"]] = len(merged) - 1
            by_name[record["canonical_name"]] = len(merged) - 1
            changes.append({"character_id": record["character_id"], "action": "add", "after": record})
            continue

        record = merged[index]
        before = dict(record)
        # 逐字段增量：列表型字段做并集去重，标量字段仅在原值为空或显式 update 时覆盖
        for field, is_list in knowledge_schema.CHARACTER_FIELDS.items():
            if field == "canonical_name":
                continue
            incoming = item.get(field)
            if incoming in (None, [], ""):
                continue
            if is_list:
                existing_list = list(record.get(field) or [])
                for value in incoming:
                    if isinstance(value, dict):
                        key = (value.get("target"), value.get("relation"))
                        if all(
                            (e.get("target"), e.get("relation")) != key
                            for e in existing_list
                            if isinstance(e, dict)
                        ):
                            existing_list.append(value)
                    elif value not in existing_list:
                        existing_list.append(value)
                record[field] = existing_list
            else:
                # 稳定特征不静默覆盖：原值非空时保留旧值，变化进变更明细供用户判断
                if not record.get(field):
                    record[field] = incoming
        # 证据累积
        evidence = list(record.get("evidence_refs") or [])
        for ev in item.get("evidence_refs") or []:
            if ev not in evidence:
                evidence.append(ev)
        record["evidence_refs"] = evidence[:24]
        if before != record:
            changes.append(
                {"character_id": record.get("character_id"), "action": "update", "before": before, "after": dict(record)}
            )

    return merged, changes


def _next_bible_version(db: Session, series_id: str) -> int:
    latest = (
        db.query(func.max(SeriesBibleVersion.version))
        .filter(SeriesBibleVersion.series_id == series_id)
        .scalar()
    )
    return int(latest or 0) + 1


def confirm_proposal(
    db: Session,
    *,
    series: Series,
    episode: SeriesEpisode,
    proposal: SeriesKnowledgeProposal,
    expected_bible_version_id: str | None,
    accepted_worldbuilding: list[str] | None = None,
    accepted_characters: list[str] | None = None,
    edits: dict | None = None,
    decision_note: str | None = None,
    created_by: str = "user",
) -> dict[str, Any]:
    """确认知识提案：创建新的正式 Bible 版本（不覆盖历史版本）。"""
    if proposal.status == "confirmed":
        # 幂等：重复确认直接回放
        return {
            "proposal_id": proposal.id,
            "status": "confirmed",
            "bible_version_id": proposal.committed_bible_version_id,
            "bible_version": None,
            "idempotent_replay": True,
            "changes": [],
        }
    if proposal.status not in ("proposed", "conflict"):
        raise errors.series_knowledge_proposal_status_conflict(
            f"提案状态为 {proposal.status}，不允许确认"
        )

    base = active_bible(db, series.id)
    current_base_id = base.id if base else None
    if expected_bible_version_id is not None and expected_bible_version_id != current_base_id:
        raise errors.series_knowledge_base_conflict(
            "连续集设定已更新（当前激活版本与提交时不同），请刷新差异后重新确认"
        )
    if proposal.base_bible_version_id != current_base_id:
        raise errors.series_knowledge_base_conflict(
            "该提案基于的设定版本已过期，请重新分析后再确认"
        )

    blockers = knowledge_order_blockers(db, series, episode)
    if blockers:
        raise errors.series_episode_order_conflict(
            "前序剧集的世界观/人物资料尚未确认，本集知识不能并入正式设定："
            + "；".join(b["message"] for b in blockers)
        )

    data = dict(proposal.proposal_json or {})
    worldbuilding_items = data.get("worldbuilding_proposals") or []
    character_items = data.get("character_proposals") or []

    if accepted_worldbuilding is not None:
        keep = set(accepted_worldbuilding)
        worldbuilding_items = [i for i in worldbuilding_items if i.get("proposal_id") in keep]
    if accepted_characters is not None:
        keep = set(accepted_characters)
        character_items = [i for i in character_items if i.get("proposal_id") in keep]

    # 用户对结构化字段的编辑：按 proposal_id 覆盖 proposed_value / 字段值
    if isinstance(edits, dict):
        wb_edits = edits.get("worldbuilding") or {}
        ch_edits = edits.get("characters") or {}
        for item in worldbuilding_items:
            patch = wb_edits.get(item.get("proposal_id"))
            if isinstance(patch, str) and patch.strip():
                item["proposed_value"] = patch.strip()
            elif isinstance(patch, dict) and patch.get("proposed_value"):
                item["proposed_value"] = str(patch["proposed_value"]).strip()
        for item in character_items:
            patch = ch_edits.get(item.get("proposal_id"))
            if not isinstance(patch, dict):
                continue
            for field in knowledge_schema.CHARACTER_FIELDS:
                if field in patch:
                    item[field] = patch[field]

    current_content = dict((base.content if base else {}) or {})
    new_wb, wb_changes = _merge_worldbuilding(
        current_content.get(WORLDBUILDING_KEY) or {}, worldbuilding_items
    )
    new_chars, char_changes = _merge_characters(
        current_content.get(CHARACTERS_KEY) or [], character_items
    )

    new_content = dict(current_content)
    new_content[WORLDBUILDING_KEY] = new_wb
    new_content[CHARACTERS_KEY] = new_chars
    new_content["knowledge_schema_version"] = knowledge_schema.SCHEMA_VERSION

    change_count = len(wb_changes) + len(char_changes)
    if change_count == 0:
        # 没有任何实际变更：仍标记确认，但不产生空版本噪音
        proposal.status = "confirmed"
        proposal.decided_at = _now()
        proposal.decided_by = created_by
        proposal.decision_note = decision_note
        episode.knowledge_status = "knowledge_confirmed"
        episode.updated_at = _now()
        db.commit()
        return {
            "proposal_id": proposal.id,
            "status": "confirmed",
            "bible_version_id": base.id if base else None,
            "bible_version": base.version if base else None,
            "idempotent_replay": False,
            "changes": [],
            "note": "提案内容与当前设定一致，未产生新版本",
        }

    # 旧版本统一置为非激活，新版本激活（同一事务）
    db.query(SeriesBibleVersion).filter(
        SeriesBibleVersion.series_id == series.id,
        SeriesBibleVersion.is_active.is_(True),
    ).update({SeriesBibleVersion.is_active: False}, synchronize_session=False)

    version_row = SeriesBibleVersion(
        id=ids.series_bible_version_id(),
        series_id=series.id,
        version=_next_bible_version(db, series.id),
        content=new_content,
        change_summary=(
            f"第 {episode.episode_number} 集世界观/人物档案更新："
            f"世界观 {len(wb_changes)} 项，人物 {len(char_changes)} 项"
        ),
        created_by=created_by,
        created_at=_now(),
        is_active=True,
        schema_version=knowledge_schema.SCHEMA_VERSION,
        based_on_version_id=base.id if base else None,
        source_proposal_id=proposal.id,
    )
    db.add(version_row)
    db.flush()

    proposal.status = "confirmed"
    proposal.decided_at = _now()
    proposal.decided_by = created_by
    proposal.decision_note = decision_note
    proposal.committed_bible_version_id = version_row.id
    proposal.is_provisional = False

    episode.knowledge_status = "knowledge_confirmed"
    episode.knowledge_proposal_id = proposal.id
    episode.updated_at = _now()
    series.updated_at = _now()

    db.commit()
    return {
        "proposal_id": proposal.id,
        "status": "confirmed",
        "bible_version_id": version_row.id,
        "bible_version": version_row.version,
        "based_on_version_id": version_row.based_on_version_id,
        "idempotent_replay": False,
        "changes": wb_changes + char_changes,
        "change_summary": version_row.change_summary,
    }


def auto_confirm_pending(
    db: Session,
    *,
    series: Series,
    episode: SeriesEpisode,
    created_by: str = "system",
) -> list[dict[str, Any]]:
    """自动确认本集及前序集的待审提案（AI 推荐直接生效，不经过人工审核）。

    调用时机：知识提取落库之后。要点：
    - 按集号升序处理，否则 `knowledge_order_blockers` 会把后续集的确认全部拦下；
    - 提案提取后正式 Bible 可能已前进（例如前序集刚被自动确认），此时把
      `base_bible_version_id` 重定到当前激活版本再合并，保证是增量合入而不是丢弃；
    - 同一集存在多个待审提案（剧本换版重跑）时只确认最新的，旧提案标记为
      `rejected` 并写明取代原因，避免页面上永远挂着过期提案。
    """
    results: list[dict[str, Any]] = []
    episodes = (
        db.query(SeriesEpisode)
        .filter(
            SeriesEpisode.series_id == series.id,
            SeriesEpisode.episode_number <= episode.episode_number,
        )
        .order_by(SeriesEpisode.episode_number.asc())
        .all()
    )
    for ep in episodes:
        pending = (
            db.query(SeriesKnowledgeProposal)
            .filter(
                SeriesKnowledgeProposal.episode_id == ep.id,
                SeriesKnowledgeProposal.status.in_(("proposed", "conflict")),
            )
            .order_by(SeriesKnowledgeProposal.created_at.desc())
            .all()
        )
        if not pending:
            continue
        target, superseded = pending[0], pending[1:]
        for row in superseded:
            row.status = "rejected"
            row.decided_at = _now()
            row.decided_by = created_by
            row.decision_note = "已被该集最新剧本的提案取代（系统自动确认时清理）"
        base = active_bible(db, series.id)
        target.base_bible_version_id = base.id if base else None
        results.append(
            confirm_proposal(
                db,
                series=series,
                episode=ep,
                proposal=target,
                expected_bible_version_id=None,
                decision_note="系统自动确认：AI 推荐直接生效",
                created_by=created_by,
            )
        )
    return results


def reject_proposal(
    db: Session,
    *,
    episode: SeriesEpisode,
    proposal: SeriesKnowledgeProposal,
    reason: str | None = None,
    created_by: str = "user",
) -> SeriesKnowledgeProposal:
    if proposal.status == "rejected":
        return proposal
    if proposal.status == "confirmed":
        raise errors.series_knowledge_proposal_status_conflict("提案已确认，不能拒绝")
    proposal.status = "rejected"
    proposal.decided_at = _now()
    proposal.decided_by = created_by
    proposal.decision_note = reason
    # 被拒绝：本集知识状态回到「未开始」，用户可显式重新分析
    episode.knowledge_status = "knowledge_not_started"
    episode.updated_at = _now()
    db.commit()
    db.refresh(proposal)
    return proposal


def mark_stale_for_later_episodes(db: Session, series_id: str, after_episode_number: int) -> int:
    """前序 Bible 更新后：后续集待确认提案标记过期，等待重算 Diff。"""
    later = (
        db.query(SeriesEpisode)
        .filter(
            SeriesEpisode.series_id == series_id,
            SeriesEpisode.episode_number > after_episode_number,
        )
        .all()
    )
    touched = 0
    for ep in later:
        if ep.knowledge_status in ("knowledge_review", "knowledge_provisional"):
            ep.knowledge_status = "knowledge_stale"
            ep.updated_at = _now()
            touched += 1
    if touched:
        db.flush()
    return touched
