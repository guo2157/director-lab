"""统一资产就绪门禁：所有分镜图生成入口共用的后端闸口。

核心规则（2026-11 简化）：所有必需角色、场景、道具的图片均已**真实生成完成**
且文件有效，并且没有正在生成的必需资产，才允许开始分镜图生成。

人工审核仅作留痕，不再作为门禁（2026-12 产品口径）：必需资产只要生成完成、
文件有效且在途任务为空即可放行；审核结论不影响分镜图生成。
Project.assets_review_status 仍是项目级遗留字段，不参与任何判定。

设计约束：
- 就绪状态由后端根据实际资产数据计算，前端传入的任何标志不可绕过；
- 必需性规则（2026-12-15 修订）：角色定妆图、场景基准图、`anchor_required=True` 的道具
  锚定图为必需资产。`anchor_required` 由解析阶段按「是否被任一镜头的结构化 `Shot.props`
  引用」回填（script_parse 步骤 6.0），因此该字段反映真实生成需求，不再是恒 False 的
  空字段。分镜图编译（prompt_qc._visible_props / ref_inject）对「本镜可见」的道具一律
  要求锚定图，与这里的口径一致；两边若不一致会导致本闸口放行、批量生成随即 409
  reference_asset_missing（实测 3 个项目全部 ready=True 却一镜都提交不了）。
- 检查的是资产真实状态（指针、版本有效性、文件存在、在途任务、审核结论），
  不是记录存在性；
- 返回值携带分项统计（角色/场景/道具各自的 total/done/reviewed），供前端展示
  「角色 5/5 场景 3/4 道具 2/3」与「已审 3/5」这类进度。
"""
from __future__ import annotations

import threading
import time
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy.orm import Session

from app.core.config import get_settings, stored_path
from app.models import Asset, Character, Job, Project, Prop, Scene
from app.services.review_policy import get_review_policy

# 文件存在性正缓存：命中的路径在 TTL 内不再做一次 stat。
# 只缓存「存在」结果，不缓存「不存在」——资产生成落盘后必须立刻被门禁看到，
# 否则用户重新生成成功仍会被旧的 file_missing 判断拦住。
_FILE_EXISTS_TTL_SECONDS = 10.0
_FILE_EXISTS_CACHE_MAX = 2048
_file_exists_cache: dict[str, float] = {}
_file_exists_lock = threading.Lock()

# 就绪状态（由后端计算，禁止前端直传）
GATE_READY = "ASSETS_READY"
GATE_INCOMPLETE = "ASSETS_INCOMPLETE"
GATE_GENERATING = "ASSETS_GENERATING"
GATE_PENDING_REVIEW = "ASSETS_PENDING_REVIEW"

# 阻断原因 → 建议操作（审核相关文案只在开关开启时才会出现）
_SUGGESTIONS = {
    "asset_missing": "请在资产库生成该资产图片",
    "asset_generating": "请等待该资产生成任务完成",
    "asset_invalid": "该资产版本已失效，请重新生成",
    "asset_file_missing": "资产文件缺失，请重新生成该资产",
    "asset_pending_review": "请在资产库审核该资产",
    "asset_review_rejected": "该资产审核未通过，请重新生成或替换后再审核",
}

# 资产类型 → 中文名（前端文案与后端统计共用同一口径）
ASSET_TYPE_LABELS = {"character": "角色", "scene": "场景", "prop": "道具"}


@dataclass
class GateItem:
    """单个不合格资产的阻断明细。"""

    asset_id: str | None
    name: str
    asset_type: str  # character / scene / prop
    reason: str  # asset_missing / asset_generating / asset_invalid / asset_file_missing /
    #              asset_pending_review / asset_review_rejected（后两者仅审核开关开启时出现）
    detail: str = ""
    entity_id: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "asset_id": self.asset_id,
            "entity_id": self.entity_id,
            "name": self.name,
            "asset_type": self.asset_type,
            "asset_type_label": ASSET_TYPE_LABELS.get(self.asset_type, self.asset_type),
            "reason": self.reason,
            "detail": self.detail,
            "suggestion": _SUGGESTIONS.get(self.reason, ""),
        }


@dataclass
class GateResult:
    """门禁判定结果：ready + 状态 + 分项统计 + 阻断明细。"""

    ready: bool
    status: str
    reason_code: str  # assets_incomplete / assets_generating / project_not_found
    message: str
    blockers: list[GateItem] = field(default_factory=list)
    summary: dict[str, dict[str, int]] = field(default_factory=dict)

    @property
    def total(self) -> int:
        return sum(g.get("total", 0) for g in self.summary.values())

    @property
    def done(self) -> int:
        return sum(g.get("done", 0) for g in self.summary.values())

    def to_dict(self) -> dict[str, Any]:
        return {
            "ready": self.ready,
            "status": self.status,
            "reason_code": self.reason_code,
            "message": self.message,
            "total": self.total,
            "done": self.done,
            "summary": self.summary,
            "blockers": [b.to_dict() for b in self.blockers],
        }


def _stat_media_file(file_path: str) -> bool:
    p = stored_path(file_path)
    if not p.is_absolute():
        if p.exists():
            return True
        p = get_settings().media_dir / p
    return p.exists()


def media_file_exists(file_path: str | None) -> bool:
    """校验资产文件真实存在。

    兼容两种存储口径：file_path 已含 media_dir 前缀（如 data/media/xxx.png，
    相对后端工作目录，executor 落库口径）时按原样解析；为裸文件名时再按
    media_dir 拼接。避免 media_dir / file_path 产生双重前缀导致校验误报。

    「存在」结果按短 TTL 缓存：门禁在批量任务/多次请求中会反复校验同一批资产，
    网络存储（NFS/对象存储挂载）上每次 stat 都很贵；「不存在」不缓存，保证
    生成落盘后立即放行。
    """
    if not file_path:
        return False
    now = time.monotonic()
    with _file_exists_lock:
        expiry = _file_exists_cache.get(file_path)
        if expiry is not None and expiry > now:
            return True
    exists = _stat_media_file(file_path)
    with _file_exists_lock:
        if exists:
            if len(_file_exists_cache) >= _FILE_EXISTS_CACHE_MAX:
                _file_exists_cache.clear()
            _file_exists_cache[file_path] = now + _FILE_EXISTS_TTL_SECONDS
        else:
            _file_exists_cache.pop(file_path, None)
    return exists


# 兼容旧调用名（其他模块历史上引用的是私有名）
_media_file_exists = media_file_exists


def _entity_inflight_ids(db: Session, project_id: str) -> set[tuple[str, str]]:
    """项目内在途资产生成任务：{(类型, 实体 id)}。

    资产生成任务的特征：job_type=generate_keyframe 且 params 携带
    __character_id__ / __scene_id__ / __prop_id__ 之一（与 generate.py 落库口径一致）。
    """
    rows = (
        db.query(Job.params)
        .filter(
            Job.project_id == project_id,
            Job.job_type == "generate_keyframe",
            Job.status.in_(["queued", "running", "submission_unknown"]),
        )
        .all()
    )
    out: set[tuple[str, str]] = set()
    for (params,) in rows:
        if not isinstance(params, dict):
            continue
        for key, kind in (
            ("__character_id__", "character"),
            ("__scene_id__", "scene"),
            ("__prop_id__", "prop"),
        ):
            entity_id = params.get(key)
            if entity_id:
                out.add((kind, str(entity_id)))
    return out


def _load_assets(db: Session, asset_ids: list[str | None]) -> dict[str, Asset]:
    """一次 IN 查询批量取回资产，替代逐实体 db.get 造成的 N+1。"""
    ids = [i for i in asset_ids if i]
    if not ids:
        return {}
    rows = db.query(Asset).filter(Asset.id.in_(ids)).all()
    return {a.id: a for a in rows}


def _check_one_asset(
    *,
    asset_id: str | None,
    asset: Asset | None,
    name: str,
    asset_type: str,
    entity_id: str | None,
    inflight: set[tuple[str, str]],
    missing_detail: str,
    invalid_detail: str,
    file_detail: str,
    review_enabled: bool = False,
) -> GateItem | None:
    """校验单个必需资产：指针 → 版本有效性 → 文件存在 →（可选）人工审核。返回阻断项或 None。"""
    generating = (asset_type, entity_id or "") in inflight

    def _blocked(reason: str, detail: str) -> GateItem:
        # 有在途生成任务时统一归因为「生成中」：用户需要的是「等它跑完」，
        # 而不是「去重新生成一张」——后者会造成重复提交。
        if generating:
            return GateItem(asset_id, name, asset_type, "asset_generating", f"{detail}（生成中）", entity_id)
        return GateItem(asset_id, name, asset_type, reason, detail, entity_id)

    if not asset_id:
        return _blocked("asset_missing", missing_detail)
    a = asset
    if a is None:
        return _blocked("asset_invalid", invalid_detail)
    if a.validity != "current":
        return _blocked("asset_invalid", f"{invalid_detail}（{a.validity}）")
    if not media_file_exists(a.file_path):
        return _blocked("asset_file_missing", f"{file_detail}：{a.file_path}")
    if review_enabled:
        # 审核开关开启时才读取审核字段；未审核(NULL) 与驳回都会阻断，
        # 但「生成中」优先级更高（用户需要的是等生成，不是去审核旧版本）。
        if a.review_status in ("rejected", "revision_required"):
            comment = (a.review_comment or "").strip()
            detail = f"审核未通过：{comment}" if comment else "审核未通过"
            return _blocked("asset_review_rejected", detail)
        if a.review_status != "approved":
            return _blocked("asset_pending_review", f"资产待审核（v{a.version}）")
    return None


def _reviewed_count(assets: dict[str, Asset], asset_ids: list[str | None]) -> int:
    """已审核通过的资产数（只统计当前必需资产指针指向的行）。"""
    return sum(
        1
        for i in asset_ids
        if i and (a := assets.get(i)) is not None and a.review_status == "approved"
    )


def evaluate_assets_gate(db: Session, project_id: str) -> GateResult:
    """计算项目资产就绪状态（每次调用基于实时数据，不缓存结论）。

    判定顺序：
    1. 必需资产存在、版本有效、文件存在（缺失/失效/文件缺失 → ASSETS_INCOMPLETE）
    2. 阻断项中存在在途生成任务 → ASSETS_GENERATING（提示等待而非重新生成）
    3. 全部通过 → ASSETS_READY

    人工审核不再参与阻断（审核仅留痕）；GATE_PENDING_REVIEW 保留用于兼容旧响应。
    """
    project = db.get(Project, project_id)
    if project is None:
        return GateResult(False, GATE_INCOMPLETE, "project_not_found", "项目不存在")
    policy = get_review_policy(project)
    # 2026-12 产品口径：人工审核不再作为分镜图生成的前置门禁（审核仅留痕）。
    # policy 只用于 summary.reviewed 统计，不参与阻断判定——否则进度面板显示
    # 「当前阶段：分镜出图」，用户点「分镜图」却被 409 拦住，两个口径互相矛盾。
    review_enabled = False

    inflight = _entity_inflight_ids(db, project_id)
    blockers: list[GateItem] = []

    characters = db.query(Character).filter(Character.project_id == project_id).all()
    scene_rows = db.query(Scene).filter(Scene.project_id == project_id).all()
    # 道具必需性口径（2026-12-15 二次修订）：
    # `Prop.anchor_required` 现在由解析阶段回填（script_parse 步骤 6.0）——凡被任一
    # 镜头的结构化 `Shot.props` 引用的道具即为 True。因此这里按它过滤是**安全的**，
    # 不再是「全项目无写入路径、恒为 False」的假过滤。
    #
    # 演进过程：最初只统计 anchor_required=True → 因字段恒 False 导致一个道具都不
    # 算必需，闸口 ready=True 而分镜图编译（prompt_qc._visible_props / ref_inject
    # 对可见道具一律要求锚定图）随即 409；于是临时改为统计全部道具。但那会让
    # 没被任何镜头引用的道具也进入分母，用户永远进不了分镜图页。
    # 补齐写入路径后回到按字段过滤：必需性 = 是否真的被镜头引用，两边口径自然一致。
    props = db.query(Prop).filter(Prop.project_id == project_id, Prop.anchor_required.is_(True)).all()
    # 指针资产一次批量取回，避免逐实体 db.get 的 N+1
    assets = _load_assets(db, (
        [c.portrait_asset_id for c in characters]
        + [sc.baseline_asset_id for sc in scene_rows]
        + [p.anchor_asset_id for p in props]
    ))

    char_blockers = [
        b
        for c in characters
        if (
            b := _check_one_asset(
                asset_id=c.portrait_asset_id,
                asset=assets.get(c.portrait_asset_id) if c.portrait_asset_id else None,
                name=c.name,
                asset_type="character",
                entity_id=c.id,
                inflight=inflight,
                missing_detail="角色缺少定妆图",
                invalid_detail="定妆图已失效",
                file_detail="定妆图文件缺失",
                review_enabled=review_enabled,
            )
        )
    ]
    scene_blockers = [
        b
        for sc in scene_rows
        if (
            b := _check_one_asset(
                asset_id=sc.baseline_asset_id,
                asset=assets.get(sc.baseline_asset_id) if sc.baseline_asset_id else None,
                name=sc.title or sc.id,
                asset_type="scene",
                entity_id=sc.id,
                inflight=inflight,
                missing_detail="场景缺少基准图",
                invalid_detail="基准图已失效",
                file_detail="基准图文件缺失",
                review_enabled=review_enabled,
            )
        )
    ]
    prop_blockers = [
        b
        for p in props
        if (
            b := _check_one_asset(
                asset_id=p.anchor_asset_id,
                asset=assets.get(p.anchor_asset_id) if p.anchor_asset_id else None,
                name=p.name,
                asset_type="prop",
                entity_id=p.id,
                inflight=inflight,
                missing_detail="必需道具缺少锚定图",
                invalid_detail="锚定图已失效",
                file_detail="锚定图文件缺失",
                review_enabled=review_enabled,
            )
        )
    ]

    # done 只统计「已生成完成」，审核阻断不计入 done 扣减：
    # 前端要展示「角色 5/5，已审 3/5」，待审核不能把已生成的数量显示成 4/5。
    review_reasons = {"asset_pending_review", "asset_review_rejected"}

    def _done(rows: list, blockers: list[GateItem]) -> int:
        return len(rows) - sum(1 for b in blockers if b.reason not in review_reasons)

    summary = {
        "character": {"total": len(characters), "done": _done(characters, char_blockers)},
        "scene": {"total": len(scene_rows), "done": _done(scene_rows, scene_blockers)},
        "prop": {"total": len(props), "done": _done(props, prop_blockers)},
    }
    if policy.asset_review:
        # 只有开关开启时才增加 reviewed 计数，保证关闭时输出与 Phase C 完全一致。
        summary["character"]["reviewed"] = _reviewed_count(
            assets, [c.portrait_asset_id for c in characters]
        )
        summary["scene"]["reviewed"] = _reviewed_count(
            assets, [sc.baseline_asset_id for sc in scene_rows]
        )
        summary["prop"]["reviewed"] = _reviewed_count(assets, [p.anchor_asset_id for p in props])
    blockers = char_blockers + scene_blockers + prop_blockers

    if not blockers:
        return GateResult(True, GATE_READY, "", "", summary=summary)

    if all(b.reason == "asset_generating" for b in blockers):
        return GateResult(
            False,
            GATE_GENERATING,
            "assets_generating",
            "必需资产仍在生成中，请等待生成任务完成后再生成分镜图",
            blockers,
            summary,
        )

    if all(b.reason in ("asset_pending_review", "asset_review_rejected") for b in blockers):
        return GateResult(
            False,
            GATE_PENDING_REVIEW,
            "assets_pending_review",
            "必需资产尚未通过人工审核，请先在资产库完成审核",
            blockers,
            summary,
        )

    names = "、".join(
        f"{ASSET_TYPE_LABELS.get(b.asset_type, b.asset_type)}:{b.name}" for b in blockers[:5]
    )
    more = f" 等 {len(blockers)} 项" if len(blockers) > 5 else ""
    return GateResult(
        False,
        GATE_INCOMPLETE,
        "assets_incomplete",
        f"必需资产图片尚未全部生成完成（{names}{more}），请先在资产库补齐",
        blockers,
        summary,
    )


def assert_assets_gate(db: Session, project_id: str) -> None:
    """门禁断言：未就绪时抛出结构化 AppError（含分项统计与阻断明细）。

    所有创建分镜图生成任务的入口（API / 批量 / Agent / 执行器）统一调用本函数，
    payload 携带 blockers 明细与 summary 统计。
    """
    from app.services import errors

    result = evaluate_assets_gate(db, project_id)
    if result.ready:
        return
    raise errors.AppError(
        result.reason_code,
        result.message,
        409,
        blockers=[b.to_dict() for b in result.blockers],
        gate_status=result.status,
        summary=result.summary,
    )
