"""资产计划的持久化与参考依赖绑定（从 asset_plan.py 拆出）。

- 参考槽位白名单只在这里定义一次，杜绝「新增参考位时漏改多处硬编码」；
- ``PlanCache`` 把项目内已有计划与依赖一次性预取到内存，
  批量生成时不再逐实体 ``query(...).first()`` + ``flush()`` 形成 N+1。
"""
from dataclasses import dataclass, field

from sqlalchemy.orm import Session

from app.models import ids
from app.models.asset_plan import AssetPlan, AssetPlanDependency
from app.services.plan_naming import make_media_path

# 分镜图槽位：角色身份 / 服装 / 场景 / 道具
KEYFRAME_SLOTS = (
    "ref_identity", "ref_character_2", "ref_scene", "ref_prop",
    "ref_character_3", "ref_character_4", "ref_character_5", "ref_character_6",
)
# 分镜视频槽位：当前分镜图 / 角色 / 场景 / 上一镜末帧
CLIP_SLOTS = (
    "ref_image", "ref_identity", "ref_character_2", "ref_prop", "ref_prev_frame",
    "ref_character_3", "ref_character_4", "ref_character_5", "ref_character_6",
)
# 兼容旧调用名：白名单与槽位定义同源，不再各自维护一份
KEYFRAME_ALLOWED_SLOTS = KEYFRAME_SLOTS
CLIP_ALLOWED_SLOTS = CLIP_SLOTS


@dataclass
class PlanCache:
    """项目内资产计划与依赖的内存索引（批量路径专用）。"""

    plans: dict[str, AssetPlan] = field(default_factory=dict)
    deps: dict[str, dict[str, AssetPlanDependency]] = field(default_factory=dict)


def load_plan_cache(db: Session, project_id: str) -> PlanCache:
    """一次性预取项目全部资产计划与依赖。"""
    cache = PlanCache()
    plans = db.query(AssetPlan).filter(AssetPlan.project_id == project_id).all()
    cache.plans = {p.asset_key: p for p in plans}
    if not plans:
        return cache
    deps = (
        db.query(AssetPlanDependency)
        .filter(AssetPlanDependency.plan_id.in_([p.id for p in plans]))
        .all()
    )
    for dep in deps:
        cache.deps.setdefault(dep.plan_id, {})[dep.slot] = dep
    return cache


def upsert_plan(db: Session, project, plan_type: str, asset_key: str, prompt: str,
                owner_type: str, owner_id: str, name: str,
                episode: int | None = None, seq: int | None = None,
                cache: PlanCache | None = None) -> AssetPlan:
    if cache is not None:
        plan = cache.plans.get(asset_key)
    else:
        plan = (
            db.query(AssetPlan)
            .filter(AssetPlan.project_id == project.id, AssetPlan.asset_key == asset_key)
            .first()
        )
    path = make_media_path(project.id, asset_key, plan_type)
    if plan is None:
        plan = AssetPlan(
            id=ids.asset_plan_id(), project_id=project.id, plan_type=plan_type,
            asset_key=asset_key, media_path=path, prompt=prompt, status="pending",
            owner_type=owner_type, owner_id=owner_id, episode=episode, seq=seq, version=1,
        )
        db.add(plan)
        db.flush()
        if cache is not None:
            cache.plans[asset_key] = plan
            cache.deps.setdefault(plan.id, {})
    else:
        # 名称与路径固定不可变：key 与 path 绝不改动；
        # 提示词随最新解析结果刷新（内容可变，名称/路径不变）
        if prompt and plan.prompt != prompt:
            plan.prompt = prompt
    return plan


def bind_dep(db: Session, plan: AssetPlan, slot: str, ref_key: str,
             ref_plan: AssetPlan | None, cache: PlanCache | None = None) -> None:
    if cache is not None:
        dep = cache.deps.setdefault(plan.id, {}).get(slot)
    else:
        dep = (
            db.query(AssetPlanDependency)
            .filter(AssetPlanDependency.plan_id == plan.id, AssetPlanDependency.slot == slot)
            .first()
        )
    if dep is None:
        dep = AssetPlanDependency(
            id=ids.asset_plan_dep_id(), plan_id=plan.id, slot=slot,
            ref_key=ref_key, ref_plan_id=ref_plan.id if ref_plan else None,
            ref_path=ref_plan.media_path if ref_plan else None,
        )
        db.add(dep)
        db.flush()
        if cache is not None:
            cache.deps.setdefault(plan.id, {})[slot] = dep
    else:
        dep.ref_key = ref_key
        dep.ref_plan_id = ref_plan.id if ref_plan else None
        dep.ref_path = ref_plan.media_path if ref_plan else None


def prune_deps(db: Session, plan: AssetPlan, allowed: tuple,
               active_slots: set[str] | None = None,
               cache: PlanCache | None = None) -> int:
    """清理不再有效的槽位依赖，返回删除条数。

    两类清理：
    1. 槽位名不在 allowed 白名单里（如早期错误绑定的 ref_prev_frame）
    2. ``active_slots`` 给出时，槽位名虽合法但本次已不再需要
       （角色不再出场 / 场景变更 / 道具移除）

    第 2 类是 2026-11-21 补的，修一个会直接导致 409 的缺陷：

        镜头原本 beats 里有三个人（江屿/林晚/苏晚），依赖绑了
        ref_identity + ref_character_2 + ref_character_3。
        后来剧本改成两人（苏晚戏份删除）→ 主体角色只剩两人，
        但 _prune_deps 只按「槽位名是否合法」判断，ref_character_3
        名字完全合法因此被保留 → 注入时把苏晚的定妆图塞进身份槽
        → 门禁 audit_reference_slots 判 identity_reference_leak
        → 整单 409「角色苏晚不是本镜主体角色」。

    结论：槽位名的合法性不等于该槽位当前仍然需要。必须按「本次实际
    绑定到的槽位集合」清理，否则删角色/删道具/换场景都会留下幽灵依赖。
    """
    if cache is not None:
        stale = list(cache.deps.get(plan.id, {}).values())
    else:
        stale = (
            db.query(AssetPlanDependency)
            .filter(AssetPlanDependency.plan_id == plan.id)
            .all()
        )
    removed = 0
    for dep in stale:
        if dep.slot not in allowed or (
            active_slots is not None and dep.slot not in active_slots
        ):
            db.delete(dep)
            removed += 1
            if cache is not None:
                cache.deps.get(plan.id, {}).pop(dep.slot, None)
    if removed:
        db.flush()
    return removed
