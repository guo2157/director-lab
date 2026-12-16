"""本集资产匹配与提案服务（V5）：确定性规则，不调用 LLM。

职责：
1. 从本集分析结果提取角色/场景/道具候选（名称 + 原文证据 + 外观/用途描述）。
2. 与系列已确认公共资产（active）做确定性匹配，产出六动作提案：
   `reuse_existing` / `add_variant` / `create_shared` / `keep_episode_local` /
   `unresolved` / `ignore`。
3. 提案审核：单条确认 / 拒绝 / 批量确认（白名单）/ 资产库变更后重算。

纪律（计划 §6 / §7 / §8）：
- 名称精确匹配只产生**提案**；同名不代表同一身份，正式合并必须用户显式确认。
- 证据必须可回溯：quote 直接从剧本原文按行截取，构造上即可定位。
- 无有效证据的 reuse / add_variant 强制降级为 unresolved。
- 一个子任务失败/过期不影响其他提案状态；重算只重算提案，不重跑制作解析。
- 不改 `narrative_status` / `knowledge_status` / `state_version` / Bible 版本。
"""
from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy.orm import Session

from app.models import (
    Asset,
    Series,
    SeriesAsset,
    SeriesAssetProposal,
    SeriesAssetVariant,
    SeriesEpisode,
    SeriesScriptVersion,
)
from app.models import ids
from app.models.series_asset import (
    ASSET_PROPOSAL_ACTIONS,
    ASSET_PROPOSAL_STATUS,
    CONFIDENCE_LEVELS,
    SERIES_ASSET_TYPES,
)
from app.services import errors

from . import asset_library_service, knowledge_commit_service

SCHEMA_VERSION = "series_asset_v1"

_ENTITY_KEYS: dict[str, str] = {
    "character": "characters",
    "scene": "scenes",
    "prop": "props",
}

# 场景/道具的视觉状态关键词 → 变体类型（确定性规则，可单测）
_SCENE_VARIANT_KEYWORDS: tuple[tuple[tuple[str, ...], str, str], ...] = (
    (("破坏", "废墟", "坍塌", "烧毁"), "condition", "破坏状态"),
    (("雨", "雪", "雾", "风暴"), "weather", "恶劣天气"),
    (("夜", "黄昏", "清晨", "白天", "正午"), "environment", "时间环境"),
    (("灯火", "灯光", "烛光", "霓虹"), "lighting", "灯光状态"),
)

_PROP_VARIANT_KEYWORDS: tuple[tuple[tuple[str, ...], str, str], ...] = (
    (("损坏", "断裂", "破碎", "破损", "烧焦"), "condition", "损坏状态"),
    (("修复", "升级", "改装", "强化"), "condition", "升级状态"),
)

# 道具准入关键词：有独立剧情意义的道具才建议进入公共库
_PROP_SHARED_KEYWORDS = ("关键", "唯一", "线索", "武器", "戒指", "信物", "钥匙", "令牌", "地图", "铜哨")


def _now() -> datetime:
    return datetime.now().replace(microsecond=0)


def _norm(text: str | None) -> str:
    return asset_library_service.normalize_name(text)


# ---------------------------------------------------------------- 候选提取


def _narrative(script_version: SeriesScriptVersion) -> dict[str, Any]:
    validation = dict(script_version.validation_result or {})
    return dict(validation.get("narrative") or {})


def _find_quotes(content: str, name: str, *, limit: int = 2) -> list[dict[str, Any]]:
    """从原文按行截取包含候选名的短证据（构造上必可定位，不伪造）。"""
    if not content or not name:
        return []
    quotes: list[dict[str, Any]] = []
    for raw_line in content.splitlines():
        line = raw_line.strip()
        if not line or name not in line:
            continue
        quotes.append({"quote": line[:300], "located": True})
        if len(quotes) >= limit:
            break
    return quotes


def _mention_count(content: str, name: str) -> int:
    if not content or not name:
        return 0
    return content.count(name)


# 项目实体表的名称列（Scene 用 title，Character/Prop 用 name）
_ENTITY_NAME_COLUMN: dict[str, str] = {
    "character": "name",
    "scene": "title",
    "prop": "name",
}


def _strip_separators(text: str | None) -> str:
    """去掉名称里的分隔符，用于跨表述匹配。

    2026-12-15 实测：系列资产提案名与项目实体名常只差分隔符/前缀，
    精确匹配会把本可挂接的资产判成「本集还没有可挂接的项目资产」：
      提案 `老柯照相馆·暗房`  vs 项目 `照相馆暗房`
      提案 `老柯照相馆·后巷`  vs 项目 `老柯照相馆后巷`
    `normalize_name` 只处理大小写/全半角/空白，不动 `·`、`-`、`_`、`（）`。
    这里把这些分隔符连同书名号一起剥掉再做比较。
    """
    if not text:
        return ""
    dropped = set("·・-—_、,，.。()（）[]【】<>《》\"'“”‘’/\\|~～")
    return "".join(ch for ch in str(text) if ch not in dropped).strip()


# 从属/亲属限定语：`苏莞的爸爸` 不是 `苏莞`，`陈屿的相机` 也不是 `陈屿`
_QUALIFIER_PREFIXES = ("的", "之")


def _loose_containment_ok(a: str, b: str) -> bool:
    """双向包含是否可信：较短名须是较长名的整体扩展，且扩展部分不能用「的/之」引出限定语。

    2026-12-15 连续集实测：提案 `苏莞的爸爸` 因包含 `苏莞` 被唯一命中，
    实体的 portrait_asset_id 直接挂成了苏莞的定妆图（父亲的卡片显示年轻女性）。
    `老柯照相馆·暗房` ⊃ `照相馆暗房` 这类前缀扩展仍照常命中。
    """
    if not a or not b:
        return False
    if a == b:
        return True
    shorter, longer = (a, b) if len(a) <= len(b) else (b, a)
    idx = longer.find(shorter)
    if idx < 0:
        return False
    rest = longer[:idx] + longer[idx + len(shorter):]
    return not rest.startswith(_QUALIFIER_PREFIXES)


def _entity_by_name(db: Session, model, asset_type: str, project_id: str, name: str):
    """按名称在项目内定位实体。

    先精确匹配（归一化后），失败则退回「去分隔符 + 去共同前缀/后缀」的宽松匹配。
    宽松匹配只在**唯一命中**时采纳，多个候选仍视为未匹配——避免把
    「老柯照相馆·暗房」错挂到「老柯照相馆·柜台」。
    """
    column_name = _ENTITY_NAME_COLUMN.get(asset_type, "name")
    column = getattr(model, column_name)
    exact = db.query(model).filter(model.project_id == project_id, column == name).first()
    if exact is not None:
        return exact

    target = _strip_separators(name)
    if not target:
        return None
    rows = db.query(model).filter(model.project_id == project_id).all()
    # 先看剥分隔符后是否**完全相等**：这是最强信号，多个相等也取第一个
    for row in rows:
        # column_name 是字符串属性名；column 是 SQLAlchemy 列对象，只能用于 filter，
        # 不能传给 getattr（会抛 TypeError: attribute name must be string）。
        if _strip_separators(getattr(row, column_name, None)) == target:
            return row
    # 再退回双向包含，且只在唯一命中时采纳（多个候选必须判未匹配，
    # 否则「老柯照相馆」会随机挂到暗房/柜台/后巷/天台之一）
    hits = []
    for row in rows:
        candidate = _strip_separators(getattr(row, column_name, None))
        if _loose_containment_ok(candidate, target):
            hits.append(row)
    if len(hits) == 1:
        return hits[0]
    return None


def _project_entity_id(
    db: Session, project_id: str | None, asset_type: str, name: str
) -> str | None:
    """在**本集自己的项目**内定位同名实体（同项目定位，不是跨集身份合并）。"""
    if not project_id or not name:
        return None
    from app.models import Character, Prop, Scene

    model = {"character": Character, "scene": Scene, "prop": Prop}.get(asset_type)
    if model is None:
        return None
    row = _entity_by_name(db, model, asset_type, project_id, name)
    return row.id if row is not None else None


def _bible_character_names(db: Session, series_id: str) -> set[str]:
    active = knowledge_commit_service.active_bible(db, series_id)
    content = dict((active.content if active else {}) or {})
    names: set[str] = set()
    for item in content.get("character_profiles") or []:
        if not isinstance(item, dict):
            continue
        if item.get("canonical_name"):
            names.add(_norm(item["canonical_name"]))
        for alias in item.get("aliases") or []:
            names.add(_norm(str(alias)))
    return {n for n in names if n}


def _scene_variant(item: dict[str, Any]) -> dict[str, str] | None:
    summary = str(item.get("summary") or "")
    for keywords, variant_type, name in _SCENE_VARIANT_KEYWORDS:
        if any(k in summary for k in keywords):
            return {"variant_type": variant_type, "name": name, "description": summary[:400]}
    return None


def _prop_variant(item: dict[str, Any]) -> dict[str, str] | None:
    usage = str(item.get("usage") or "")
    for keywords, variant_type, name in _PROP_VARIANT_KEYWORDS:
        if any(k in usage for k in keywords):
            return {"variant_type": variant_type, "name": name, "description": usage[:400]}
    return None


def _character_variant(item: dict[str, Any]) -> dict[str, str] | None:
    costume = str(item.get("costume") or "").strip()
    if costume:
        return {
            "variant_type": "outfit",
            "name": costume[:120],
            "description": costume[:400],
        }
    return None


def extract_candidates(
    db: Session, *, episode: SeriesEpisode, script_version: SeriesScriptVersion
) -> list[dict[str, Any]]:
    """从分析结果提取候选；无分析结果时返回空（不猜名称）。"""
    narrative = _narrative(script_version)
    if not narrative:
        return []
    content = script_version.content or ""
    candidates: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()
    for asset_type, key in _ENTITY_KEYS.items():
        for item in narrative.get(key) or []:
            if isinstance(item, str):
                item = {"name": item}
            if not isinstance(item, dict):
                continue
            name = str(item.get("name") or "").strip()[:200]
            if not name:
                continue
            dedupe = (asset_type, _norm(name))
            if dedupe in seen:
                continue
            seen.add(dedupe)
            payload: dict[str, Any] = {
                "source": "narrative_analysis",
                "entity_id": _project_entity_id(db, episode.project_id, asset_type, name),
                "mention_count": _mention_count(content, name),
            }
            for field in ("role_in_episode", "appearance", "costume", "summary", "usage"):
                if item.get(field):
                    payload[field] = str(item[field])[:600]
            if asset_type == "character":
                variant = _character_variant(item)
            elif asset_type == "scene":
                variant = _scene_variant(item)
            else:
                variant = _prop_variant(item)
            if variant:
                payload["visual_variant"] = variant
            candidates.append(
                {
                    "asset_type": asset_type,
                    "name": name,
                    "payload": payload,
                    "evidence": _find_quotes(content, name),
                }
            )
            if len(candidates) >= 120:
                return candidates
    return candidates


# ---------------------------------------------------------------- 匹配规则


def _active_identities(db: Session, series_id: str, asset_type: str) -> list[SeriesAsset]:
    return (
        db.query(SeriesAsset)
        .filter(
            SeriesAsset.series_id == series_id,
            SeriesAsset.asset_type == asset_type,
            SeriesAsset.lifecycle_status == "active",
        )
        .all()
    )


def _should_be_shared(
    asset_type: str, payload: dict[str, Any], *, in_bible: bool
) -> tuple[bool, str]:
    mentions = int(payload.get("mention_count") or 0)
    if asset_type == "character":
        if in_bible:
            return True, "已存在于已确认的人物档案"
        if payload.get("role_in_episode"):
            return True, "剧本给出了明确的人物身份描述"
        if mentions >= 2:
            return True, "本集多次出现，具有持续出场价值"
        return False, "仅单次提及且无身份描述，建议保留为本集临时资源"
    if asset_type == "scene":
        if payload.get("summary"):
            return True, "剧本给出了稳定的地点描述"
        if mentions >= 2:
            return True, "多次出现的地点"
        return False, "缺少稳定地点描述，建议保留为本集临时资源"
    usage = str(payload.get("usage") or "")
    if any(k in usage for k in _PROP_SHARED_KEYWORDS):
        return True, "道具具备独立剧情意义"
    if mentions >= 2:
        return True, "道具在本集多次出现"
    return False, "通用/消耗类道具，默认保留为本集临时资源"


def match_candidate(
    db: Session,
    *,
    series: Series,
    candidate: dict[str, Any],
    bible_names: set[str],
) -> dict[str, Any]:
    """确定性匹配：返回 action / confidence / reason / target / 候选列表。"""
    asset_type = candidate["asset_type"]
    name = candidate["name"]
    payload = candidate["payload"]
    normalized = _norm(name)
    identities = _active_identities(db, series.id, asset_type)
    exact: list[SeriesAsset] = []
    alias_hits: list[SeriesAsset] = []
    fuzzy: list[SeriesAsset] = []
    for row in identities:
        row_name = _norm(row.canonical_name)
        if row_name == normalized:
            exact.append(row)
        elif normalized and normalized in {_norm(a) for a in (row.aliases or [])}:
            alias_hits.append(row)
        elif normalized and (
            (row_name and (normalized in row_name or row_name in normalized))
        ):
            fuzzy.append(row)
    # 同名多目标：不判定为同一人，交用户选择
    if len(exact) > 1:
        return {
            "action": "unresolved",
            "confidence": "low",
            "reason": f"系列内存在 {len(exact)} 个同名资产，无法确定是哪一个",
            "target": None,
            "candidates": exact,
        }
    if exact:
        target = exact[0]
        return _classify_matched(
            db,
            asset_type=asset_type,
            payload=payload,
            target=target,
            confidence="high",
            reason=f"规范名与系列资产「{target.canonical_name}」完全一致",
        )
    if len(alias_hits) == 1:
        target = alias_hits[0]
        return _classify_matched(
            db,
            asset_type=asset_type,
            payload=payload,
            target=target,
            confidence="medium",
            reason=f"别名命中系列资产「{target.canonical_name}」的别名",
        )
    if len(alias_hits) > 1:
        return {
            "action": "unresolved",
            "confidence": "low",
            "reason": "别名命中多个系列资产，需人工选择",
            "target": None,
            "candidates": alias_hits,
        }
    if fuzzy:
        return {
            "action": "unresolved",
            "confidence": "low",
            "reason": "名称相近但不确定是同一实体，需人工确认",
            "target": None,
            "candidates": fuzzy,
        }
    in_bible = normalized in bible_names
    shared, why = _should_be_shared(asset_type, payload, in_bible=in_bible)
    if shared:
        return {
            "action": "create_shared",
            "confidence": "high" if in_bible else "medium",
            "reason": why,
            "target": None,
            "candidates": [],
        }
    return {
        "action": "keep_episode_local",
        "confidence": "medium",
        "reason": why,
        "target": None,
        "candidates": [],
    }


def _classify_matched(
    db: Session,
    *,
    asset_type: str,
    payload: dict[str, Any],
    target: SeriesAsset,
    confidence: str,
    reason: str,
) -> dict[str, Any]:
    variant = payload.get("visual_variant")
    if variant:
        existing = (
            db.query(SeriesAssetVariant)
            .filter(
                SeriesAssetVariant.series_asset_id == target.id,
                SeriesAssetVariant.variant_type == variant["variant_type"],
                SeriesAssetVariant.name == variant["name"],
                SeriesAssetVariant.lifecycle_status == "active",
            )
            .first()
        )
        if existing is not None:
            return {
                "action": "reuse_existing",
                "confidence": confidence,
                "reason": f"{reason}；已存在同名变体「{variant['name']}」，直接复用",
                "target": target,
                "candidates": [],
                "matched_variant_id": existing.id,
            }
        return {
            "action": "add_variant",
            "confidence": confidence,
            "reason": f"{reason}；本集出现新的视觉状态「{variant['name']}」，建议在该身份下新增变体",
            "target": target,
            "candidates": [],
        }
    return {
        "action": "reuse_existing",
        "confidence": confidence,
        "reason": reason,
        "target": target,
        "candidates": [],
    }


# ---------------------------------------------------------------- 提案生成


def build_idempotency_key(
    episode_id: str,
    script_version_id: str,
    library_version: int,
    asset_type: str,
    name: str,
) -> str:
    return f"asset:{episode_id}:{script_version_id}:{library_version}:{asset_type}:{_norm(name)}"


def _latest_decided(
    db: Session, episode_id: str, script_version_id: str
) -> set[tuple[str, str]]:
    """已被用户确认/拒绝的候选：重算时不再重复生成。"""
    rows = (
        db.query(SeriesAssetProposal)
        .filter(
            SeriesAssetProposal.episode_id == episode_id,
            SeriesAssetProposal.series_script_version_id == script_version_id,
            SeriesAssetProposal.status.in_(("confirmed", "rejected")),
        )
        .all()
    )
    return {(r.candidate_type, _norm(r.candidate_name)) for r in rows}


def generate_proposals(
    db: Session,
    *,
    series: Series,
    episode: SeriesEpisode,
    script_version: SeriesScriptVersion,
    commit: bool = True,
) -> dict[str, Any]:
    """生成/刷新本集资产匹配提案（幂等；不重跑制作解析）。"""
    candidates = extract_candidates(db, episode=episode, script_version=script_version)
    if not candidates:
        return {
            "episode_id": episode.id,
            "generated": 0,
            "updated": 0,
            "superseded": 0,
            "asset_library_version": asset_library_service.library_version(series),
            "note": "本集尚无角色/场景/道具分析结果，未生成提案",
        }

    lib_version = asset_library_service.library_version(series)
    active_bible = knowledge_commit_service.active_bible(db, series.id)
    bible_names = _bible_character_names(db, series.id)
    decided = _latest_decided(db, episode.id, script_version.id)

    generated = 0
    updated = 0
    current_keys: set[str] = set()

    for candidate in candidates:
        if (candidate["asset_type"], _norm(candidate["name"])) in decided:
            continue
        matched = match_candidate(
            db, series=series, candidate=candidate, bible_names=bible_names
        )
        action = matched["action"]
        confidence = matched["confidence"]
        reason = matched["reason"]
        evidence = candidate["evidence"]
        # 证据防伪：原文中定位不到的候选不可信 → 一律降级为待确认
        if not evidence:
            action = "unresolved"
            confidence = "low"
            reason = reason + "；原文中未找到可定位证据，已降级为待确认"
        if confidence not in CONFIDENCE_LEVELS:
            confidence = "low"

        candidate_payload = dict(candidate["payload"])
        target = matched.get("target")
        if target is not None:
            candidate_payload["target_asset_name"] = target.canonical_name
            candidate_payload["target_asset_id"] = target.asset_id
        if matched.get("matched_variant_id"):
            candidate_payload["matched_variant_id"] = matched["matched_variant_id"]
        if matched.get("candidates"):
            candidate_payload["candidate_ids"] = [c.id for c in matched["candidates"]]
            candidate_payload["candidate_names"] = [
                c.canonical_name for c in matched["candidates"]
            ]

        key = build_idempotency_key(
            episode.id, script_version.id, lib_version, candidate["asset_type"], candidate["name"]
        )
        current_keys.add(key)
        existing = (
            db.query(SeriesAssetProposal)
            .filter(SeriesAssetProposal.idempotency_key == key)
            .first()
        )
        if existing is not None:
            if existing.status in ("proposed", "stale"):
                existing.candidate_payload = candidate_payload
                existing.proposed_action = action
                existing.confidence = confidence
                existing.reason = reason
                existing.evidence_refs = evidence
                existing.target_series_asset_id = target.id if target is not None else None
                existing.base_bible_version_id = active_bible.id if active_bible else None
                if existing.status == "stale":
                    existing.status = "proposed"
                updated += 1
            continue

        row = SeriesAssetProposal(
            id=ids.series_asset_proposal_id(),
            series_id=series.id,
            episode_id=episode.id,
            series_script_version_id=script_version.id,
            project_script_version_id=script_version.project_script_version_id,
            content_hash=script_version.content_hash,
            base_asset_library_version=lib_version,
            base_bible_version_id=active_bible.id if active_bible else None,
            schema_version=SCHEMA_VERSION,
            candidate_type=candidate["asset_type"],
            candidate_name=candidate["name"],
            candidate_payload=candidate_payload,
            target_series_asset_id=target.id if target is not None else None,
            proposed_action=action,
            confidence=confidence,
            reason=reason,
            evidence_refs=evidence,
            status="proposed",
            idempotency_key=key,
            created_at=_now(),
        )
        db.add(row)
        generated += 1

    # 旧基准版本的同输入提案：被本轮新提案替代
    superseded = (
        db.query(SeriesAssetProposal)
        .filter(
            SeriesAssetProposal.episode_id == episode.id,
            SeriesAssetProposal.series_script_version_id == script_version.id,
            SeriesAssetProposal.status.in_(("proposed", "stale")),
            SeriesAssetProposal.idempotency_key.notin_(current_keys),
        )
        .update({SeriesAssetProposal.status: "superseded"}, synchronize_session=False)
        if current_keys
        else 0
    )
    db.flush()
    if commit:
        db.commit()
    return {
        "episode_id": episode.id,
        "generated": generated,
        "updated": updated,
        "superseded": int(superseded or 0),
        "asset_library_version": lib_version,
        "base_bible_version_id": active_bible.id if active_bible else None,
        "note": "提案只做建议，正式身份与使用关系必须用户确认",
    }


# ---------------------------------------------------------------- 查询


def list_proposals(
    db: Session, episode_id: str, *, include_superseded: bool = False
) -> list[SeriesAssetProposal]:
    q = db.query(SeriesAssetProposal).filter(SeriesAssetProposal.episode_id == episode_id)
    if not include_superseded:
        q = q.filter(SeriesAssetProposal.status != "superseded")
    return q.order_by(
        SeriesAssetProposal.candidate_type.asc(), SeriesAssetProposal.created_at.asc()
    ).all()


def get_proposal(db: Session, episode_id: str, proposal_id: str) -> SeriesAssetProposal:
    row = db.get(SeriesAssetProposal, proposal_id)
    if row is None or row.episode_id != episode_id:
        raise errors.series_asset_proposal_not_found()
    return row


def _allowed_actions(proposal: SeriesAssetProposal) -> list[str]:
    if proposal.status == "confirmed":
        return []
    if proposal.status == "rejected":
        return ["confirm"]  # 允许恢复
    actions = ["confirm", "reject"]
    if proposal.proposed_action in ("reuse_existing", "keep_episode_local"):
        actions.append("confirm_batch_eligible" if proposal.confidence == "high" else "confirm")
    return actions


def proposal_payload(db: Session, row: SeriesAssetProposal) -> dict[str, Any]:
    target = db.get(SeriesAsset, row.target_series_asset_id) if row.target_series_asset_id else None
    candidate_ids = (row.candidate_payload or {}).get("candidate_ids") or []
    candidates = [
        db.get(SeriesAsset, cid) for cid in candidate_ids
    ]
    return {
        "proposal_id": row.id,
        "episode_id": row.episode_id,
        "series_id": row.series_id,
        "series_script_version_id": row.series_script_version_id,
        "content_hash": row.content_hash,
        "base_asset_library_version": row.base_asset_library_version,
        "base_bible_version_id": row.base_bible_version_id,
        "schema_version": row.schema_version,
        "candidate_type": row.candidate_type,
        "candidate_name": row.candidate_name,
        "candidate_payload": row.candidate_payload or {},
        "proposed_action": row.proposed_action,
        "confidence": row.confidence,
        "reason": row.reason,
        "evidence_refs": row.evidence_refs or [],
        "status": row.status,
        "reviewed_at": row.reviewed_at,
        "decision_payload": row.decision_payload,
        "target": (
            {
                "series_asset_id": target.id,
                "canonical_name": target.canonical_name,
                "asset_type": target.asset_type,
                "lifecycle_status": target.lifecycle_status,
            }
            if target is not None
            else None
        ),
        "candidate_targets": [
            {"series_asset_id": c.id, "canonical_name": c.canonical_name}
            for c in candidates
            if c is not None
        ],
        "allowed_actions": _allowed_actions(row),
        "created_at": row.created_at,
    }


def episode_matching_state(db: Session, series: Series, episode: SeriesEpisode) -> dict[str, Any]:
    """服务端聚合匹配状态（不落库，避免新增腐化字段）。"""
    current_script = (
        db.query(SeriesScriptVersion)
        .filter(SeriesScriptVersion.episode_id == episode.id)
        .order_by(SeriesScriptVersion.version.desc())
        .first()
    )
    rows = [
        r
        for r in list_proposals(db, episode.id)
        if current_script is None or r.series_script_version_id == current_script.id
    ]
    pending = [r for r in rows if r.status in ("proposed", "stale")]
    decided = [r for r in rows if r.status in ("confirmed", "rejected")]
    lib_version = asset_library_service.library_version(series)
    if not rows:
        status = "not_started"
    elif pending:
        status = "review"
    elif decided:
        status = "confirmed"
    else:
        status = "not_started"
    stale = [
        r
        for r in pending
        if r.base_asset_library_version != lib_version
        or (current_script is not None and r.content_hash != current_script.content_hash)
    ]
    if stale:
        status = "stale"
    counts: dict[str, int] = {a: 0 for a in ASSET_PROPOSAL_ACTIONS}
    for r in pending:
        if r.proposed_action in counts:
            counts[r.proposed_action] += 1
    return {
        "status": status,
        "asset_library_version": lib_version,
        "base_asset_library_version": (
            pending[0].base_asset_library_version if pending else None
        ),
        "total": len(rows),
        "pending": len(pending),
        "confirmed": len([r for r in decided if r.status == "confirmed"]),
        "stale": len(stale),
        "action_counts": counts,
        "script_version_id": current_script.id if current_script else None,
        "content_hash": current_script.content_hash if current_script else None,
    }


# ---------------------------------------------------------------- 确认 / 拒绝 / 重算


def _asset_by_name(
    db: Session, project_id: str, asset_type: str, name: str
) -> "Asset | None":
    """按名称找本集 current 资产行，精确优先、去分隔符宽松兜底。

    与 `_entity_by_name` 同样的理由：提案名常带 `·` 或额外前缀，
    精确匹配会误判「本集没有可挂接的资产」，把 create_shared 卡在
    series_asset_project_asset_missing（实测 14 条提案全被拦）。
    宽松匹配仅在唯一命中时采纳。
    """
    base = db.query(Asset).filter(
        Asset.project_id == project_id,
        Asset.asset_type == asset_type,
        Asset.validity == "current",
    )
    exact = base.filter(Asset.name == name).first()
    if exact is not None:
        return exact
    target = _strip_separators(name)
    if not target:
        return None
    rows = base.all()
    # 剥分隔符后完全相等优先（「铁皮盒」vs「铁皮盒盖子」不能靠包含关系决定）
    for a in rows:
        if _strip_separators(a.name) == target:
            return a
    hits = [
        a for a in rows if _loose_containment_ok(_strip_separators(a.name), target)
    ]
    return hits[0] if len(hits) == 1 else None


def _project_asset_for_candidate(
    db: Session,
    *,
    project_id: str | None,
    asset_type: str,
    name: str,
    entity_id: str | None,
) -> tuple[Asset | None, str | None]:
    if not project_id:
        return None, None
    from app.models import Character, Prop, Scene

    model = {"character": Character, "scene": Scene, "prop": Prop}.get(asset_type)
    pointer = {
        "character": "portrait_asset_id",
        "scene": "baseline_asset_id",
        "prop": "anchor_asset_id",
    }.get(asset_type)
    entity = db.get(model, entity_id) if (model and entity_id) else None
    if entity is not None and getattr(entity, "project_id", None) != project_id:
        entity = None
    if entity is None and model is not None:
        entity = _entity_by_name(db, model, asset_type, project_id, name)
    if entity is not None:
        asset_id = getattr(entity, pointer) if pointer else None
        if asset_id:
            asset = db.get(Asset, asset_id)
            if asset is not None:
                return asset, entity.id
        # 实体存在但尚未有视觉资产：继续按名称找本集已有资产行
        return _asset_by_name(db, project_id, asset_type, name), entity.id
    return _asset_by_name(db, project_id, asset_type, name), None


def _decision_variant(
    proposal: SeriesAssetProposal, decision: dict[str, Any]
) -> dict[str, str] | None:
    if decision.get("variant_type"):
        return {
            "variant_type": str(decision["variant_type"]),
            "name": str(decision.get("variant_name") or decision["variant_type"])[:120],
            "description": str(decision.get("variant_description") or "")[:400] or "",
        }
    payload = dict(proposal.candidate_payload or {})
    variant = payload.get("visual_variant")
    if isinstance(variant, dict) and variant.get("name"):
        return {
            "variant_type": str(variant.get("variant_type") or "outfit"),
            "name": str(variant["name"])[:120],
            "description": str(variant.get("description") or "")[:400],
        }
    return None


def confirm_proposal(
    db: Session,
    *,
    series: Series,
    episode: SeriesEpisode,
    proposal: SeriesAssetProposal,
    expected_asset_library_version: int | None = None,
    content_hash: str | None = None,
    decision: dict[str, Any] | None = None,
    commit: bool = True,
    refresh_siblings: bool = True,
    check_version: bool = True,
) -> dict[str, Any]:
    """确认一条提案：按动作落库（身份/变体/使用关系），乐观锁 + 幂等。"""
    if proposal.status == "confirmed":
        return {
            "proposal_id": proposal.id,
            "status": "confirmed",
            "idempotent_replay": True,
            "action": proposal.proposed_action,
            "result": proposal.decision_payload or {},
        }
    if proposal.status == "rejected":
        raise errors.series_asset_proposal_status_conflict(
            "提案已被拒绝；如要采纳请先重新匹配"
        )
    if proposal.status not in ("proposed", "stale"):
        raise errors.series_asset_proposal_status_conflict(
            f"提案状态为 {proposal.status}，不允许确认"
        )

    current_lib = asset_library_service.library_version(series)
    if check_version:
        if (
            expected_asset_library_version is not None
            and expected_asset_library_version != current_lib
        ):
            raise errors.series_asset_library_conflict(
                "系列资产库已更新，请刷新匹配结果后重新确认"
            )
        if proposal.base_asset_library_version != current_lib:
            raise errors.series_asset_library_conflict(
                "该提案基于的资产库版本已过期，请先重新匹配"
            )
    if (
        content_hash
        and proposal.content_hash
        and content_hash != proposal.content_hash
    ):
        raise errors.series_script_version_changed()

    data = dict(decision or {})
    action = str(data.get("action") or proposal.proposed_action)
    if action not in ASSET_PROPOSAL_ACTIONS:
        raise errors.invalid_request(f"action 须为 {ASSET_PROPOSAL_ACTIONS} 之一")
    if action in ("unresolved",):
        raise errors.invalid_request(
            "待确认项不能直接确认；请选择复用目标、标记为不同实体或保留为本集临时资源"
        )

    result: dict[str, Any] = {"action": action}
    library_changed = False

    if action in ("reuse_existing", "add_variant"):
        target_id = data.get("series_asset_id") or proposal.target_series_asset_id
        if not target_id:
            raise errors.invalid_request("复用已有资产必须指定目标系列资产")
        identity = asset_library_service.get_identity(db, series.id, str(target_id))
        if identity.lifecycle_status != "active":
            raise errors.series_asset_status_conflict("目标资产已归档或已合并，请重新匹配")
        variant = None
        if action == "add_variant":
            variant_info = _decision_variant(proposal, data)
            if variant_info is None:
                raise errors.invalid_request("新增变体必须提供变体名称与类型")
            variant = asset_library_service.create_variant(
                db,
                series=series,
                series_asset=identity,
                variant_type=variant_info["variant_type"],
                name=variant_info["name"],
                description=variant_info.get("description"),
                source_episode_id=episode.id,
                source_script_version_id=proposal.series_script_version_id,
                bump=False,
            )
        bind = asset_library_service.bind_identity_to_episode(
            db,
            series=series,
            episode=episode,
            identity=identity,
            variant=variant,
            entity_name=proposal.candidate_name,
            entity_id=(proposal.candidate_payload or {}).get("entity_id"),
            source="asset_proposal",
            script_version_id=proposal.series_script_version_id,
            content_hash=proposal.content_hash,
        )
        if variant is not None:
            variant.project_asset_id = bind["local_asset_id"]
            variant.asset_version = bind["local_asset_version"]
            variant.updated_at = _now()
        result.update(bind)
        result["series_asset_id"] = identity.id
        result["series_asset_name"] = identity.canonical_name
        library_changed = True

    elif action == "create_shared":
        payload = dict(proposal.candidate_payload or {})
        project_id = episode.project_id
        entity_id = data.get("entity_id") or payload.get("entity_id")
        anchor, resolved_entity = _project_asset_for_candidate(
            db,
            project_id=project_id,
            asset_type=proposal.candidate_type,
            name=proposal.candidate_name,
            entity_id=entity_id,
        )
        if anchor is None:
            raise errors.series_asset_project_asset_missing(
                "本集还没有可挂接的项目资产：请先确认制作解析并生成角色/场景/道具资产后再确认新增公共资产"
            )
        identity = asset_library_service.create_identity(
            db,
            series=series,
            asset=anchor,
            canonical_name=data.get("canonical_name") or proposal.candidate_name,
            asset_type=proposal.candidate_type,
            aliases=data.get("aliases") or [],
            description=payload.get("appearance") or payload.get("summary"),
            first_episode_id=episode.id,
            allow_duplicate_name=bool(data.get("force_new_identity")),
        )
        bind = asset_library_service.bind_identity_to_episode(
            db,
            series=series,
            episode=episode,
            identity=identity,
            entity_name=proposal.candidate_name,
            entity_id=resolved_entity,
            source="asset_proposal",
            script_version_id=proposal.series_script_version_id,
            content_hash=proposal.content_hash,
        )
        result.update(bind)
        result["series_asset_id"] = identity.id
        result["series_asset_name"] = identity.canonical_name
        library_changed = True

    elif action == "keep_episode_local":
        payload = dict(proposal.candidate_payload or {})
        anchor, _entity = _project_asset_for_candidate(
            db,
            project_id=episode.project_id,
            asset_type=proposal.candidate_type,
            name=proposal.candidate_name,
            entity_id=payload.get("entity_id"),
        )
        if anchor is not None:
            from app.models import EpisodeAssetRef

            existing = (
                db.query(EpisodeAssetRef)
                .filter(
                    EpisodeAssetRef.episode_id == episode.id,
                    EpisodeAssetRef.asset_id == anchor.id,
                    EpisodeAssetRef.asset_version == anchor.version,
                    EpisodeAssetRef.usage_type == proposal.candidate_type,
                )
                .first()
            )
            if existing is None:
                ref = EpisodeAssetRef(
                    id=ids.episode_asset_ref_id(),
                    episode_id=episode.id,
                    asset_id=anchor.id,
                    asset_version=anchor.version,
                    usage_type=proposal.candidate_type,
                    is_required=False,
                    source="episode_local",
                    created_at=_now(),
                    script_version_id=proposal.series_script_version_id,
                    content_hash=proposal.content_hash,
                )
                db.add(ref)
                db.flush()
                result["asset_ref_id"] = ref.id
        result["note"] = "已保留为本集临时资源，不登记为系列公共资产"

    elif action == "ignore":
        result["note"] = "已忽略该候选，不建立任何关联"

    proposal.status = "confirmed"
    proposal.reviewed_at = _now()
    proposal.reviewed_by = "user"
    proposal.decision_payload = result
    if library_changed:
        asset_library_service.bump_library_version(series)
    db.flush()

    if refresh_siblings and library_changed:
        # 资产库版本已推进：重算本集未决策提案，避免兄弟提案被误判过期
        script_version = db.get(
            SeriesScriptVersion, proposal.series_script_version_id
        )
        if script_version is not None and script_version.episode_id == episode.id:
            generate_proposals(
                db, series=series, episode=episode, script_version=script_version, commit=False
            )

    if commit:
        db.commit()
    result["asset_library_version"] = asset_library_service.library_version(series)
    return {
        "proposal_id": proposal.id,
        "status": "confirmed",
        "idempotent_replay": False,
        "action": action,
        "result": result,
        "asset_library_version": result["asset_library_version"],
    }


def reject_proposal(
    db: Session,
    *,
    series: Series,
    episode: SeriesEpisode,
    proposal: SeriesAssetProposal,
    reason: str | None = None,
    commit: bool = True,
) -> SeriesAssetProposal:
    if proposal.status == "rejected":
        return proposal
    if proposal.status == "confirmed":
        raise errors.series_asset_proposal_status_conflict("提案已确认，不能拒绝")
    proposal.status = "rejected"
    proposal.reviewed_at = _now()
    proposal.reviewed_by = "user"
    proposal.decision_payload = {"action": "reject", "reason": reason}
    db.flush()
    if commit:
        db.commit()
        db.refresh(proposal)
    return proposal


def confirm_batch(
    db: Session,
    *,
    series: Series,
    episode: SeriesEpisode,
    proposal_ids: list[str] | None = None,
    expected_asset_library_version: int | None = None,
    content_hash: str | None = None,
) -> dict[str, Any]:
    """批量确认安全项：只覆盖高置信、无歧义的复用/单集临时；其余必须逐条。"""
    if (
        expected_asset_library_version is not None
        and expected_asset_library_version != asset_library_service.library_version(series)
    ):
        raise errors.series_asset_library_conflict("系列资产库已更新，请刷新后重试")
    rows = (
        [get_proposal(db, episode.id, pid) for pid in proposal_ids]
        if proposal_ids
        else [
            r
            for r in list_proposals(db, episode.id)
            if r.status in ("proposed", "stale")
        ]
    )
    results: list[dict[str, Any]] = []
    confirmed = 0
    library_changed = False
    for row in rows:
        try:
            # 每条独立 savepoint：单条失败不污染其他已成功的确认
            with db.begin_nested():
                if row.status not in ("proposed", "stale"):
                    raise errors.series_asset_proposal_status_conflict(
                        f"提案状态为 {row.status}，不允许确认"
                    )
                # 白名单：单集临时资源不改变系列数据，可直接批；
                # 复用必须高置信且目标唯一，其余动作含歧义必须逐条。
                if row.proposed_action == "keep_episode_local":
                    pass
                elif row.proposed_action == "reuse_existing":
                    if row.confidence != "high":
                        raise errors.invalid_request("仅高置信度的复用提案可批量确认")
                    if not row.target_series_asset_id:
                        raise errors.invalid_request("复用提案缺少唯一目标，必须逐条确认")
                else:
                    raise errors.invalid_request(
                        f"动作 {row.proposed_action} 含歧义，必须逐条确认"
                    )
                out = confirm_proposal(
                    db,
                    series=series,
                    episode=episode,
                    proposal=row,
                    content_hash=content_hash,
                    commit=False,
                    refresh_siblings=False,
                    check_version=False,
                )
            if out["result"].get("series_asset_id"):
                library_changed = True
            confirmed += 1
            results.append(
                {"proposal_id": row.id, "ok": True, "action": row.proposed_action}
            )
        except errors.HTTPException as exc:  # type: ignore[attr-defined]
            detail = getattr(exc, "detail", {}) or {}
            results.append(
                {
                    "proposal_id": row.id,
                    "ok": False,
                    "error": detail.get("code") if isinstance(detail, dict) else str(detail),
                    "message": detail.get("message") if isinstance(detail, dict) else str(detail),
                }
            )
    # 一次性重算兄弟提案，避免逐条刷新造成版本抖动
    if library_changed:
        script_version = (
            db.query(SeriesScriptVersion)
            .filter(SeriesScriptVersion.episode_id == episode.id)
            .order_by(SeriesScriptVersion.version.desc())
            .first()
        )
        if script_version is not None:
            generate_proposals(
                db, series=series, episode=episode, script_version=script_version, commit=False
            )
    db.commit()
    return {
        "episode_id": episode.id,
        "confirmed": confirmed,
        "failed": len(results) - confirmed,
        "results": results,
        "asset_library_version": asset_library_service.library_version(series),
        "note": "批量确认只覆盖高置信无歧义项；歧义项需逐条处理",
    }


def review_summary(db: Session, series: Series) -> dict[str, Any]:
    """系列级待审核资产提案摘要：按动作与类型分组（只统计待决策项）。"""
    rows = (
        db.query(SeriesAssetProposal)
        .filter(
            SeriesAssetProposal.series_id == series.id,
            SeriesAssetProposal.status.in_(("proposed", "stale")),
        )
        .all()
    )
    by_action = {a: 0 for a in ASSET_PROPOSAL_ACTIONS}
    by_type = {t: 0 for t in SERIES_ASSET_TYPES}
    by_episode: dict[str, int] = {}
    for row in rows:
        if row.proposed_action in by_action:
            by_action[row.proposed_action] += 1
        if row.candidate_type in by_type:
            by_type[row.candidate_type] += 1
        by_episode[row.episode_id] = by_episode.get(row.episode_id, 0) + 1
    return {
        "series_id": series.id,
        "asset_library_version": asset_library_service.library_version(series),
        "pending_total": len(rows),
        "by_action": by_action,
        "by_type": by_type,
        "by_episode": [
            {"episode_id": ep_id, "pending": count}
            for ep_id, count in sorted(by_episode.items())
        ],
        "status": "review" if rows else "clear",
    }


def recheck_episode(
    db: Session, *, series: Series, episode: SeriesEpisode
) -> dict[str, Any]:
    """资产库版本变化后只重算提案，不重跑制作解析、不重建资产与分镜。"""
    script_version = (
        db.query(SeriesScriptVersion)
        .filter(SeriesScriptVersion.episode_id == episode.id)
        .order_by(SeriesScriptVersion.version.desc())
        .first()
    )
    if script_version is None:
        raise errors.series_script_not_found()
    out = generate_proposals(
        db, series=series, episode=episode, script_version=script_version
    )
    state = episode_matching_state(db, series, episode)
    return {
        "episode_id": episode.id,
        **out,
        "matching_status": state["status"],
        "note": "仅重算资产匹配提案，未重跑制作解析、未重建资产与分镜",
    }


def mark_stale_for_later_episodes(
    db: Session, series_id: str, *, after_episode_number: int
) -> int:
    """前序资产库变更后：后续集提案基于旧版本 → 标记需要重算。"""
    from app.models import SeriesEpisode as _Episode

    later_ids = [
        row[0]
        for row in db.query(_Episode.id)
        .filter(
            _Episode.series_id == series_id,
            _Episode.episode_number > after_episode_number,
        )
        .all()
    ]
    if not later_ids:
        return 0
    touched = (
        db.query(SeriesAssetProposal)
        .filter(
            SeriesAssetProposal.episode_id.in_(later_ids),
            SeriesAssetProposal.status == "proposed",
        )
        .update({SeriesAssetProposal.status: "stale"}, synchronize_session=False)
    )
    db.flush()
    return int(touched or 0)
