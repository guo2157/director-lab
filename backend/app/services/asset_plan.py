"""资产定义生成：解析落库后一次性定稿名称、占位路径、提示词与参考依赖。

本模块只做编排；职责已按层拆分：
- plan_naming.py：名称/路径生成（唯一权威来源，一经生成永不修改）
- plan_prompt.py：分镜图/分镜视频提示词编译 + 资产图提示词统一编译
- plan_dependency.py：计划/依赖持久化、槽位白名单与批量索引

约定：
- 名称固定：{类型前缀}_{语义片段}_{8 位短哈希}，分镜图/视频额外带镜头序号；
- 路径固定：data/media/plans/{project_id}/{asset_key}.png|mp4，生成前即确定；
- 状态：pending 待生成，成功产出后由生成环节回写 generated 与 asset_id。
"""
import logging

from sqlalchemy.orm import Session

from app.models.asset_plan import AssetPlan, AssetPlanDependency
from app.models.narrative import Character, Prop, Scene, Shot
from app.services.plan_dependency import (
    CLIP_ALLOWED_SLOTS,
    KEYFRAME_ALLOWED_SLOTS,
    bind_dep,
    load_plan_cache,
    prune_deps,
    upsert_plan,
)
from app.services.plan_naming import make_asset_key
from app.services.plan_prompt import (
    _clip_prompt,
    _keyframe_prompt,
    _shot_prop_names_for,
    compiled_asset_prompt,
)

logger = logging.getLogger(__name__)


def sync_plan_after_generate(db: Session, job, created_assets: list) -> int:
    # 生成成功后回写定义：绑定正式资产并置为已生成，名称与路径保持不变
    if not created_assets:
        return 0
    plans = (
        db.query(AssetPlan)
        .filter(AssetPlan.project_id == job.project_id, AssetPlan.status == "pending")
        .all()
    )
    if not plans:
        return 0
    by_owner: dict = {}
    for p in plans:
        if p.owner_id:
            group = p.plan_type if p.plan_type in ("character", "scene", "prop") else "shot"
            by_owner[(group, p.owner_id, p.plan_type)] = p
    shot_id = job.shot_id
    params = job.params or {}
    targets = []
    for a in created_assets:
        atype = a.get("asset_type") or "keyframe"
        if atype in ("character", "scene", "prop"):
            owner_key = {"character": "__character_id__", "scene": "__scene_id__", "prop": "__prop_id__"}[atype]
            oid = params.get(owner_key)
            if oid:
                plan = by_owner.get((atype, oid, atype))
                if plan is not None:
                    targets.append((plan, a["asset_id"]))
        elif atype in ("keyframe", "clip") and shot_id:
            plan = by_owner.get(("shot", shot_id, atype))
            if plan is not None:
                targets.append((plan, a["asset_id"]))
    for plan, asset_id in targets:
        plan.asset_id = asset_id
        plan.status = "generated"
    db.flush()
    return len(targets)


def build_asset_plans(db: Session, project, episode_start: int = 1,
                      episode_count: int = 1) -> dict:
    """为项目内全部实体定稿资产定义与依赖；幂等，可重复调用不改变既有名称与路径。"""
    stats = {"character": 0, "scene": 0, "prop": 0, "keyframe": 0, "clip": 0, "deps": 0}
    chars = db.query(Character).filter(Character.project_id == project.id).all()
    props = db.query(Prop).filter(Prop.project_id == project.id).all()
    scenes = db.query(Scene).filter(Scene.project_id == project.id).all()
    # 项目内已有计划与依赖一次性进内存，后续逐个实体只查缓存，消除 N+1
    cache = load_plan_cache(db, project.id)

    char_plans: dict[str, AssetPlan] = {}
    for c in chars:
        key = make_asset_key("character", c.name, f"{project.id}|{c.id}")
        _ch_prompt = compiled_asset_prompt(db, "character", c.id)
        char_plans[c.id] = upsert_plan(db, project, "character", key, _ch_prompt,
                                       "character", c.id, c.name, cache=cache)
        stats["character"] += 1

    prop_plans: dict[str, AssetPlan] = {}
    for p in props:
        key = make_asset_key("prop", p.name, f"{project.id}|{p.id}")
        _pp_prompt = compiled_asset_prompt(db, "prop", p.id)
        prop_plans[p.id] = upsert_plan(db, project, "prop", key, _pp_prompt,
                                       "prop", p.id, p.name, cache=cache)
        stats["prop"] += 1

    # 道具名 → 定义映射，供分镜图按提示词中的 @道具名 绑定 ref_prop
    prop_by_name: dict[str, AssetPlan] = {
        p.name: prop_plans[p.id] for p in props if p.id in prop_plans and p.name
    }
    scene_plans: dict[str, AssetPlan] = {}
    # 场景板编译（P1）：此前 compile_scene_plate 全仓无调用方，空镜规格校验全部空转。
    # 放在提示词编译之前，使其能读到 plate_text；
    # persist_fallback=False 保证无 LLM 配置时不把粗清洗结果固化成正式场景板
    # （否则 plate_text 非空即缓存命中，日后配好 LLM 也不会重新编译）。
    from app.services.scene_plate import compile_scene_plate
    _plate_stats = {"cached": 0, "llm": 0, "rules": 0, "rules_transient": 0, "error": 0}
    for s in scenes:
        try:
            _r = compile_scene_plate(db, s, persist_fallback=False, commit=False)
            _plate_stats[_r.get("source") or "rules"] = (
                _plate_stats.get(_r.get("source") or "rules", 0) + 1
            )
        except Exception as _pe:  # noqa: BLE001 - 场景板失败不阻断资产定义，仅记录
            _plate_stats["error"] += 1
            logger.warning("场景板编译失败 scene=%s: %s", s.id, _pe)
    stats["scene_plate"] = _plate_stats
    for s in scenes:
        key = make_asset_key("scene", s.title, f"{project.id}|{s.id}")
        _sc_prompt = compiled_asset_prompt(db, "scene", s.id)
        scene_plans[s.id] = upsert_plan(db, project, "scene", key, _sc_prompt,
                                        "scene", s.id, s.title, cache=cache)
        stats["scene"] += 1

    ep_end = episode_start + episode_count - 1
    shots = (
        db.query(Shot).join(Scene, Scene.id == Shot.scene_id)
        .filter(Scene.project_id == project.id, Shot.episode >= episode_start, Shot.episode <= ep_end)
        .order_by(Shot.episode, Shot.seq).all()
    )

    char_by_id = {c.id: c for c in chars}
    scene_by_id = {s.id: s for s in scenes}
    kf_plans: dict[str, AssetPlan] = {}
    prev_kf_key: dict[int, str] = {}

    from app.services.shot_cast import resolve_shot_cast

    for shot in shots:
        scene = scene_by_id.get(shot.scene_id)
        if scene is None:
            continue
        scene_plan = scene_plans.get(scene.id)
        char = char_by_id.get(shot.character_id) if shot.character_id else None
        char_plan = char_plans.get(char.id) if char else None
        idx = shot.seq
        kf_key = make_asset_key("keyframe", char.name if char else scene.title,
                                f"{project.id}|{shot.id}", seq=idx)
        # 主体角色必须与生成前门禁（prompt_compiler.audit_reference_slots）和
        # 注入器（reference_resolver）读同一份 ShotCast 出场清单：
        # 旧实现走 shot_subject_characters 的并集，会把画外音（如系统提示音）
        # 或只在姿态文本里被顺带提到的角色算成主体，导致 ref_identity 绑给
        # 非在场角色 → 生成时被 identity_reference_leak 整单 409 阻断。
        cast = resolve_shot_cast(db, shot)
        subjects = [cc.character for cc in cast.characters]
        _char_names = [c.name for c in subjects if getattr(c, "name", None)]
        _shot_prop_names = _shot_prop_names_for(shot)
        kf_prompt = _keyframe_prompt(shot, char_plan.asset_key if char_plan else None,
                                     char.name if char else None,
                                     scene_plan.asset_key if scene_plan else "", scene.title,
                                     char_names=_char_names,
                                     prop_names=_shot_prop_names)
        kf_plan = upsert_plan(db, project, "keyframe", kf_key, kf_prompt, "shot", shot.id,
                              char.name if char else scene.title, episode=shot.episode, seq=idx,
                              cache=cache)
        kf_plans[shot.id] = kf_plan
        stats["keyframe"] += 1

        # 角色槽位：按「本镜主体角色」权威口径绑定，支持多角色。
        #
        # 缺陷（2026-11-21 修复）：这里原先只读 `shot.character_id` 一个角色，
        # 于是「提示词里 @ 了两个人、参考图只给一个槽位」成为系统性现象。
        # 实测 prj_257406918e63：26 个镜头里 8 个提示词 @ 了两个角色
        # （如 sht_fa80f06453ca 的「@苏晚 … @陆屿」），但 AssetPlanDependency
        # 全部只有 ref_identity + ref_scene 两条 —— 陆屿从头到尾没有参考图，
        # 生成出来的分镜图第二个人物长相无法保证。
        #
        # 而同一份数据的实时解析器 `resolve_shot_references` 却能正确算出
        # ref_identity + ref_character_2 两个槽位 —— 两条链路口径不一致：
        # 解析器用 shot_refs.shot_subject_characters（character_id + 对白说话人
        # + 提示词 @引用 三者并集），依赖绑定只用 character_id。
        #
        # 现在统一到同一权威口径，槽位分配与解析器完全一致：
        #   主角色（character_id 命中者优先）→ ref_identity
        #   其余角色按出现顺序          → ref_character_2/3/4/5/6
        # 同一角色只占一个槽位（不再重复绑 ref_identity 与 ref_character_2）。
        primary_id = next(
            (cc.character.id for cc in cast.characters if cc.role == "primary"),
            None,
        )
        if primary_id is None:
            primary_id = next(
                (c.id for c in subjects if c.id == shot.character_id),
                subjects[0].id if subjects else None,
            )
        char_slot_seq = 0
        bound_slots: set[str] = set()
        for subj in subjects:
            subj_plan = char_plans.get(subj.id)
            if subj_plan is None:
                # 该角色还没有定妆图定义（解析阶段未建 plan），跳过并留痕
                logger.warning(
                    "分镜图缺少角色依赖定义 shot=%s character=%s(%s)",
                    shot.id, subj.name, subj.id,
                )
                continue
            if subj.id == primary_id:
                slot = "ref_identity"
            else:
                char_slot_seq += 1
                slot = f"ref_character_{char_slot_seq + 1}"
                if slot not in KEYFRAME_ALLOWED_SLOTS:
                    logger.warning(
                        "分镜图角色槽位超限 shot=%s character=%s slot=%s",
                        shot.id, subj.name, slot,
                    )
                    continue
            bind_dep(db, kf_plan, slot, subj_plan.asset_key, subj_plan, cache=cache)
            bound_slots.add(slot)
            stats["deps"] += 1
        if scene_plan:
            bind_dep(db, kf_plan, "ref_scene", scene_plan.asset_key, scene_plan, cache=cache)
            bound_slots.add("ref_scene")
            stats["deps"] += 1
        # 道具参考：按本镜**结构化道具清单**绑定（ref_prop 单槽位，取首个匹配）。
        #
        # 2026-11-24 修复：此前这里用 `extract_refs(shot.image_prompt)` 从正文里捞
        # @道具名，而两段式改造后 LLM 不再产出 image_prompt 正文（解析阶段改把道具
        # 落库到结构化字段 `shot.props`）。实测 E2E prj_7717c671b15c 第 1 集：
        # 9 个镜头 shot.props 明确有道具（黑色雨伞/深灰色外套/旧钥匙），
        # 但 extract_refs(image_prompt) 全部返回 [] —— 于是 ref_prop 槽位一个都没绑，
        # 道具锚定图生成了却从未进入分镜图，模型只能凭文字猜外观。
        # 现在统一走 _shot_prop_names_for（结构化优先、@引用兜底），与提示词渲染同口径。
        _prop_names_for_bind = _shot_prop_names_for(shot)
        if prop_by_name and _prop_names_for_bind:
            for _ref_name in _prop_names_for_bind:
                _prop_plan = prop_by_name.get(_ref_name)
                if _prop_plan is not None:
                    bind_dep(db, kf_plan, "ref_prop", _prop_plan.asset_key, _prop_plan,
                             cache=cache)
                    bound_slots.add("ref_prop")
                    stats["deps"] += 1
                    break
        # 传 bound_slots：删角色/删道具/换场景后，旧槽位必须一并清理，
        # 否则残留的身份槽会在生成时触发 identity_reference_leak → 409。
        prune_deps(db, kf_plan, KEYFRAME_ALLOWED_SLOTS, bound_slots, cache=cache)

        clip_key = make_asset_key("clip", char.name if char else scene.title,
                                  f"{project.id}|{shot.id}", seq=idx)
        clip_prompt = _clip_prompt(shot, kf_plan.asset_key, char_plan.asset_key if char_plan else None,
                                   char.name if char else None,
                                   scene_plan.asset_key if scene_plan else "", scene.title,
                                   prev_kf_key.get(shot.episode))
        clip_plan = upsert_plan(db, project, "clip", clip_key, clip_prompt, "shot", shot.id,
                                char.name if char else scene.title, episode=shot.episode,
                                seq=idx, cache=cache)
        stats["clip"] += 1
        bind_dep(db, clip_plan, "ref_image", kf_plan.asset_key, kf_plan, cache=cache)
        clip_bound: set[str] = {"ref_image"}
        stats["deps"] += 1
        # 视频侧同样按权威口径绑定全部主体角色（不只是 character_id）：
        # 分镜图给了两个角色参考，视频若只给一个，第二个人物会在视频里「变脸」。
        clip_slot_seq = 0
        for subj in subjects:
            subj_plan = char_plans.get(subj.id)
            if subj_plan is None:
                continue
            if subj.id == primary_id:
                slot = "ref_identity"
            else:
                clip_slot_seq += 1
                slot = f"ref_character_{clip_slot_seq + 1}"
                if slot not in CLIP_ALLOWED_SLOTS:
                    continue
            bind_dep(db, clip_plan, slot, subj_plan.asset_key, subj_plan, cache=cache)
            clip_bound.add(slot)
            stats["deps"] += 1

        # ref_prev_frame 指向的是上一镜“末帧”而非上一镜分镜图，
        # 由执行器按 shot.last_frame_asset_id 回填，此处不做错误绑定。
        # 但我要把它从清理范围里排除（执行器回填后才会存在，本轮 bound 里没有）。
        prune_deps(db, clip_plan, CLIP_ALLOWED_SLOTS, clip_bound | {"ref_prev_frame"},
                   cache=cache)
        prev_kf_key[shot.episode] = kf_plan.asset_key

    # 清理孤儿定义：镜头被新解析结果替换后，其定义与依赖不再有效
    live_shot_ids = {s.id for s in shots}
    orphan = (
        db.query(AssetPlan)
        .filter(AssetPlan.project_id == project.id,
                AssetPlan.owner_type == "shot",
                AssetPlan.asset_id.is_(None))
        .all()
    )
    for plan in orphan:
        if plan.owner_id and plan.owner_id not in live_shot_ids:
            db.query(AssetPlanDependency).filter(
                AssetPlanDependency.plan_id == plan.id
            ).delete(synchronize_session=False)
            db.delete(plan)

    db.flush()
    return stats
