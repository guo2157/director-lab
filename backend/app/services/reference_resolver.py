"""Reference Resolver（参考图解析与绑定引擎）。

对应 PROP_BINDING_PLAN.md §3/§4：
- 语义需求（分镜涉及角色/场景/道具 + 生命周期状态）→ 资产库精确查询
- 组合参考图（character_prop_binding）优先、独立图回退、offscreen/absent 保护
- 输出 Reference Manifest（槽位、asset_id、选择原因、回退原因）

设计约束：
- 图片选择逻辑为纯代码，不写进 LLM Prompt
- 所有参考图通过 asset_id 精确查找，禁止按图片索引猜身份
- 不另建资产库：组合图是关系（CharacterPropBinding）的附属视觉参考
- 替换 shot_refs.inject_asset_refs 的状态驱动部分；启发式保留为降级路径
"""
from dataclasses import dataclass, field
from functools import lru_cache
import hashlib
from pathlib import Path

from sqlalchemy.orm import Session

from app.models import (
    Asset,
    Character,
    CharacterPropBinding,
    Prop,
    PropLifecycleEvent,
    PropShotState,
    Scene,
    Shot,
)


@dataclass
class SlotSelection:
    """一个参考槽位的选择结果。"""

    slot: str
    asset_id: str
    asset_type: str
    file_path: str | None
    source: str                     # portrait / anchor / binding:cpb_xxx / scene_anchor
    note: str | None = None
    replaces: list[str] = field(default_factory=list)


@dataclass
class FallbackRecord:
    """一条回退记录：为何未按首选方案选择。"""

    entity_id: str
    kind: str                       # prop / binding
    reason: str
    used: str


@dataclass
class ReferenceManifest:
    """Reference Manifest：本次生成的完整参考图清单与决策记录。"""

    shot_id: str
    slots: list[SlotSelection] = field(default_factory=list)
    fallbacks: list[FallbackRecord] = field(default_factory=list)
    lifecycle_snapshot_version: int = 0

    def to_dict(self) -> dict:
        return {
            "version": 1,
            "shot_id": self.shot_id,
            "slots": [
                {
                    "slot": s.slot,
                    "asset_id": s.asset_id,
                    "asset_type": s.asset_type,
                    "file_path": s.file_path,
                    "source": s.source,
                    "note": s.note,
                    "replaces": s.replaces,
                }
                for s in self.slots
            ],
            "fallbacks": [
                {"entity_id": f.entity_id, "kind": f.kind,
                 "reason": f.reason, "used": f.used}
                for f in self.fallbacks
            ],
            "lifecycle_snapshot_version": self.lifecycle_snapshot_version,
        }


class ReferenceContext:
    """一次请求/批次内复用的参考图解析快照。

    批量生成分镜图时，原本每个镜头都要重新加载全项目角色/道具/生命周期/
    绑定/资产；这里按项目一次性预取，后续镜头只做内存查询，消除
    「镜头数 ×（角色数 + 道具数 + 绑定查询）」的 N+1。

    快照在创建时冻结，调用方应在不修改这些实体的请求段内复用。
    """

    def __init__(self, db: Session, project_id: str):
        self.db = db
        self.project_id = project_id
        self._shots: dict[str, Shot] = {}

        self.characters = (
            db.query(Character).filter(Character.project_id == project_id).all()
        )
        self.characters_by_id = {c.id: c for c in self.characters}
        self.scenes_by_id = {
            s.id: s
            for s in db.query(Scene).filter(Scene.project_id == project_id).all()
        }
        self.props = db.query(Prop).filter(Prop.project_id == project_id).all()

        self.states_by_shot: dict[str, list[PropShotState]] = {}
        for st in (
            db.query(PropShotState)
            .filter(PropShotState.project_id == project_id)
            .all()
        ):
            self.states_by_shot.setdefault(st.shot_id, []).append(st)

        bindings = (
            db.query(CharacterPropBinding)
            .filter(
                CharacterPropBinding.project_id == project_id,
                CharacterPropBinding.review_status == "confirmed",
            )
            .all()
        )
        self.bindings_by_prop: dict[str, list[CharacterPropBinding]] = {}
        # shared 关系「全员在场」校验的预计算集合：解析阶段只做子集判断，
        # 不再为每个镜头临时遍历该道具的全部绑定行。
        self.holder_ids_by_prop: dict[str, set[str]] = {}
        for b in bindings:
            self.bindings_by_prop.setdefault(b.prop_id, []).append(b)
            self.holder_ids_by_prop.setdefault(b.prop_id, set()).add(b.character_id)

        event_ids = {
            eid
            for b in bindings
            for eid in (b.valid_from_event, b.valid_until_event)
            if eid
        }
        self.events_by_id: dict[str, PropLifecycleEvent] = {}
        if event_ids:
            rows = (
                db.query(PropLifecycleEvent)
                .filter(PropLifecycleEvent.id.in_(event_ids))
                .all()
            )
            self.events_by_id = {e.id: e for e in rows}

        # 只预取会被解析器用到的指针资产（实体定妆/基准/锚定图 + 组合图）
        asset_ids = {
            aid
            for aid in (
                [c.portrait_asset_id for c in self.characters]
                + [s.baseline_asset_id for s in self.scenes_by_id.values()]
                + [p.anchor_asset_id for p in self.props]
                + [b.anchor_asset_id for b in bindings]
            )
            if aid
        }
        self.assets_by_id: dict[str, Asset] = {}
        if asset_ids:
            rows = db.query(Asset).filter(Asset.id.in_(asset_ids)).all()
            self.assets_by_id = {a.id: a for a in rows}

    def shot(self, shot_id: str) -> Shot | None:
        if shot_id not in self._shots:
            shot = self.db.get(Shot, shot_id)
            if shot is not None:
                self._shots[shot_id] = shot
        return self._shots.get(shot_id)

    def scene(self, scene_id: str | None) -> Scene | None:
        return self.scenes_by_id.get(scene_id) if scene_id else None

    def valid_asset(self, asset_id: str | None) -> Asset | None:
        """取有效（current validity）资产；锚定缺失/失效返回 None。"""
        if not asset_id:
            return None
        a = self.assets_by_id.get(asset_id)
        if a is None or (a.validity or "current") != "current":
            return None
        return a

    def states_for(self, shot_id: str) -> list[PropShotState]:
        return self.states_by_shot.get(shot_id, [])

    def bindings_for(self, prop_id: str) -> list[CharacterPropBinding]:
        return self.bindings_by_prop.get(prop_id, [])

    def event_active(self, event_id: str | None) -> bool:
        """有效期边界事件是否有效：事件存在且未被 rejected/superseded。"""
        if event_id is None:
            return True
        ev = self.events_by_id.get(event_id)
        if ev is None:
            # 事件不存在（可能被清理）：边界不可考，关系不生效
            return False
        if ev.review_status == "rejected":
            return False
        return ev.supersedes_id is None

    def portrait_of(self, character_id: str) -> str | None:
        c = self.characters_by_id.get(character_id)
        return c.portrait_asset_id if c else None

    def find_binding(
        self, character_ids: set[str], prop_id: str
    ) -> CharacterPropBinding | None:
        """查找有效且已确认的绑定关系：角色在镜头中、有效期边界事件均有效、
        组合图存在且有效。"""
        if not character_ids:
            return None
        for b in self.bindings_for(prop_id):
            if b.character_id not in character_ids:
                continue
            if not self.event_active(b.valid_from_event):
                continue
            if b.valid_until_event and not self.event_active(b.valid_until_event):
                continue
            if self.valid_asset(b.anchor_asset_id) is None:
                continue
            return b
        return None


def resolve_shot_references(
    db: Session,
    shot_id: str,
    project_id: str,
    *,
    target: str = "keyframe",
    context: ReferenceContext | None = None,
) -> ReferenceManifest:
    """解析一个分镜的参考图清单（Reference Resolver 主入口，纯代码无 LLM）。

    流程（PROP_BINDING_PLAN.md §3.2）：
    1. 收集语义需求：镜头主角色、提示词 @引用实体、道具生命周期状态
    2. 逐实体解析资产：组合图优先 → 独立图回退 → offscreen/absent 保护
    3. 输出 ReferenceManifest（槽位、asset_id、来源、回退原因）

    context 由批量调用方传入时复用同一份项目快照；单镜调用不传则按需构建。
    """
    from app.services.ref_inject import _project_entity_names, extract_refs_resolved

    ctx = context or ReferenceContext(db, project_id)
    shot = ctx.shot(shot_id)
    if shot is None:
        raise ValueError(f"shot_not_found: {shot_id}")
    scene = ctx.scene(shot.scene_id)
    manifest = ReferenceManifest(shot_id=shot_id)

    # ---- 场景槽位 ----
    if scene is not None:
        scene_anchor = ctx.valid_asset(getattr(scene, "baseline_asset_id", None))
        if scene_anchor is not None:
            manifest.slots.append(SlotSelection(
                slot="ref_scene", asset_id=scene_anchor.id, asset_type="scene",
                file_path=scene_anchor.file_path, source="scene_anchor",
                note=scene.title,
            ))

    # ---- 角色槽位 ----
    characters = ctx.characters
    # 「本镜出场角色」必须与门禁 audit_reference_slots 用同一个定义，
    # 否则注入器放进 ref_character_N 的配角会被门禁判为 identity_reference_leak
    # 而整单 409（实测：小马问牛伯伯，牛伯伯的名字只出现在 dialogue 正文里，
    # 注入器据此判定「在镜内」并占 ref_character_2，门禁按主体角色集合判定泄漏）。
    #
    # Phase 2 起权威来源 = ShotCast 单一出场清单（shot_cast.resolve_shot_cast）：
    # 有 shot_plan 契约时以契约为准（画外声音不占身份槽位），无契约走旧口径
    # （shot_subject_characters：character_id + 对白说话人 + @引用 + 动作文本）。
    # 刻意不含「名字出现在 dialogue 正文」的子串匹配：
    # 台词里被谈论的人不等于在画面里，拿它去占身份槽就是拿脸部一致性做赌注。
    from app.services.shot_cast import resolve_shot_cast
    cast = resolve_shot_cast(db, shot)
    subject_ids = set(cast.character_ids)
    selected_chars: list[tuple[Character, Asset]] = []
    used_slots = 0
    for c in characters:
        asset = ctx.valid_asset(c.portrait_asset_id)
        if asset is None:
            continue
        if c.id not in subject_ids:
            continue
        selected_chars.append((c, asset))
    # 主角色占 ref_identity，其余依次占 ref_character_2/3/...
    primary = next(
        ((c, a) for c, a in selected_chars if c.id == shot.character_id),
        selected_chars[0] if selected_chars else None,
    )
    others = [(c, a) for c, a in selected_chars if (c, a) != primary]
    if primary is not None:
        c, a = primary
        manifest.slots.append(SlotSelection(
            slot="ref_identity", asset_id=a.id, asset_type="character",
            file_path=a.file_path, source="portrait", note=c.name,
        ))
        used_slots += 1
    for i, (c, a) in enumerate(others, start=2):
        if i > 6:  # ref_character_2..6 上限（槽位 9 留 3 个给场景/道具/连续性）
            manifest.fallbacks.append(FallbackRecord(
                entity_id=c.id, kind="character",
                reason="slot_limit", used="skip"))
            continue
        manifest.slots.append(SlotSelection(
            slot=f"ref_character_{i}", asset_id=a.id, asset_type="character",
            file_path=a.file_path, source="portrait", note=c.name,
        ))
        used_slots += 1

    # ---- 道具槽位（生命周期状态驱动 + 组合图优先）----
    states = ctx.states_for(shot_id)
    state_by_prop = {st.prop_id: st for st in states}
    prop_ids_with_state = set(state_by_prop)
    props = ctx.props
    # 道具沿用结构化字段 + @引用 提取（2026-11-24 修复）。
    # 原实现只用 extract_refs(shot.image_prompt)：两段式改造后 LLM 不再产出
    # image_prompt（由 STORYBOARD_TEMPLATE 渲染），正文里只有「涉及道具：深灰色外套」
    # 这类纯文本、没有 @道具名，extract_refs 恒返回 [] —— 于是道具锚定图
    # 100% 不注入。实测 E2E prj_7717c671b15c：shot.props=['深灰色外套']、
    # 锚定图 ast_4a9725062ef3 有效，但 job 的 __media__ 只有 3 个槽位、无 ref_prop。
    # 现在优先读结构化 shot.props（与 prompt_compiler._shot_props 同口径），
    # 提示词 @引用 仅作历史数据兜底。
    # 最长优先匹配：实体名互为前缀时贪婪正则会吞并长名（『老柯』vs『老柯照相馆天台』），
    # 造成道具/场景引用丢失，实测 2026-12-15。
    _known = _project_entity_names(db, project_id)
    mentioned: set[str] = set()
    for text in (shot.image_prompt or "", shot.video_prompt or ""):
        mentioned.update(extract_refs_resolved(text, _known))
    structured: set[str] = set()
    _raw_props = getattr(shot, "props", None)
    if isinstance(_raw_props, list):
        structured = {str(x).strip() for x in _raw_props if str(x or "").strip()}
    elif isinstance(_raw_props, str) and _raw_props.strip():
        import json as _json
        try:
            _parsed = _json.loads(_raw_props)
        except (ValueError, TypeError):
            _parsed = None
        if isinstance(_parsed, list):
            structured = {str(x).strip() for x in _parsed if str(x or "").strip()}
        else:
            structured = {x.strip() for x in _raw_props.replace("，", ",").split(",") if x.strip()}
    props_to_resolve: list[tuple[Prop, PropShotState | None]] = []
    if cast.source == "shot_plan":
        # 契约路径：道具集合以 visible_props 为准（ShotCast 已做生命周期保护性
        # 合并：absent 剔除、offscreen/occluded 不注入），与提示词「只出现」清单
        # 同一份出场清单（P0-4 修复：参考图与提示词道具集合不再各算一套）
        for cp in cast.props:
            if not cp.reference_required:
                manifest.fallbacks.append(FallbackRecord(
                    entity_id=cp.prop.id, kind="prop",
                    reason="prop_offscreen", used="not_injected"))
                continue
            props_to_resolve.append((cp.prop, state_by_prop.get(cp.prop.id)))
    else:
        for p in props:
            st = state_by_prop.get(p.id)
            in_shot = p.name in mentioned or p.name in structured or p.id in prop_ids_with_state
            if in_shot:
                props_to_resolve.append((p, st))

    char_ids_in_shot = {c.id for c, _ in selected_chars}
    prop_slot_seq = 0
    for p, st in props_to_resolve:
        existence = st.existence_state if st else "unknown"
        visibility = st.visibility if st else "unknown"
        interaction = st.interaction_state if st else "unassigned"

        # 保护规则：不存在 → 不注入并禁止；画外/遮挡 → 不强制入画
        if existence in ("not_introduced", "destroyed", "consumed"):
            manifest.fallbacks.append(FallbackRecord(
                entity_id=p.id, kind="prop",
                reason=f"prop_{existence}", used="negative_constraint"))
            continue
        if visibility in ("offscreen", "occluded"):
            manifest.fallbacks.append(FallbackRecord(
                entity_id=p.id, kind="prop",
                reason=f"prop_{visibility}", used="not_injected"))
            continue

        # 先探测绑定关系是否存在（用于回退原因记录，与组合图有效性分开判定）
        binding_probe = next(
            (b for b in ctx.bindings_for(p.id) if b.character_id in char_ids_in_shot),
            None,
        )

        prop_asset = ctx.valid_asset(p.anchor_asset_id)
        if prop_asset is None:
            manifest.fallbacks.append(FallbackRecord(
                entity_id=p.id, kind="prop",
                reason="prop_anchor_missing", used="skip"))
            continue

        # 组合图优先：镜头中出现的关系角色 + confirmed 绑定 + 有效组合图
        binding = ctx.find_binding(char_ids_in_shot, p.id)
        if binding is None and binding_probe is not None:
            # 有 confirmed 绑定但组合图缺失/失效/边界失效：记录回退原因
            manifest.fallbacks.append(FallbackRecord(
                entity_id=binding_probe.id, kind="binding",
                reason="no_valid_combo_image", used="independent_refs"))
        if binding is not None:
            combo = ctx.valid_asset(binding.anchor_asset_id)
            if combo is not None:
                # shared 关系：镜头必须包含全部持有角色才可用组合图
                ok_shared = True
                if binding.relation_type == "shared":
                    # 预计算的持有角色集合是纯内存查表，避免逐镜头重复聚合绑定行
                    ok_shared = ctx.holder_ids_by_prop.get(p.id, set()) <= char_ids_in_shot
                if ok_shared:
                    # 组合图替换：绑定角色的 portrait 槽位 + 该道具独立槽位
                    replaced: list[str] = []
                    holder_slot = next(
                        (s for s in manifest.slots
                         if s.asset_id == ctx.portrait_of(binding.character_id)),
                        None,
                    )
                    if holder_slot is not None:
                        replaced.append(holder_slot.asset_id)
                        manifest.slots.remove(holder_slot)
                    # 移除已加入的本道具独立槽位（若有）
                    dup = next(
                        (s for s in manifest.slots if s.asset_id == prop_asset.id),
                        None,
                    )
                    if dup is not None:
                        replaced.append(dup.asset_id)
                        manifest.slots.remove(dup)
                    manifest.slots.append(SlotSelection(
                        slot="ref_prop", asset_id=combo.id,
                        asset_type="character_prop_binding",
                        file_path=combo.file_path,
                        source=f"binding:{binding.id}",
                        note=f"{binding.relation_type} 组合图",
                        replaces=replaced,
                    ))
                    continue
                manifest.fallbacks.append(FallbackRecord(
                    entity_id=binding.id, kind="binding",
                    reason="shared_binding_incomplete_cast", used="independent_refs"))

        # placed（独立放置）：场景图 + 道具独立图；不使用携带类组合图
        if interaction == "placed" and binding is not None:
            manifest.fallbacks.append(FallbackRecord(
                entity_id=binding.id, kind="binding",
                reason="prop_placed_binding_disabled", used="independent_refs"))

        # 独立道具图回退
        prop_slot_seq += 1
        slot = "ref_prop" if prop_slot_seq == 1 else f"ref_prop_{prop_slot_seq}"
        manifest.slots.append(SlotSelection(
            slot=slot, asset_id=prop_asset.id, asset_type="prop",
            file_path=prop_asset.file_path, source="anchor", note=p.name,
        ))

    manifest.lifecycle_snapshot_version = max(
        (st.state_version for st in states), default=0)
    return manifest


def manifest_to_media(manifest: ReferenceManifest) -> dict[str, str]:
    """把 Manifest 转为语义槽位映射 {slot: file_path}（兼容 build_media_params 下游）。"""
    return {
        s.slot: s.file_path
        for s in manifest.slots if s.file_path
    }


def merge_media(base: dict[str, str], manifest: ReferenceManifest) -> dict[str, str]:
    """把 Resolver 结果合并进 @引用产出的 media，按『槽位族』整体替换。

    为什么不能直接 ``base.update(manifest_to_media(manifest))``（2026-12-15 实测）：
    两条链路对同一批道具给出的槽位分配不一致，合并后会留下孤儿槽位。

    实测 prj_9fe3cf559953 镜 7：shot.props=['旧双反相机']，@引用链把两个道具依次
    填进 ref_prop（铁皮盒）与 ref_prop_2（旧双反相机）；Resolver 按结构化 props
    只认旧双反相机并放进 ref_prop。update 之后 ref_prop 被覆盖成旧双反相机，
    但 ref_prop_2 仍是旧双反相机 → 同一张图同时占 ref_prop 与 ref_prop_2，
    prompt_compiler 判 reference_slot_duplicate 硬阻断，整个 12 镜批量 409
    （all-or-nothing，一镜都没提交）。角色槽位同理：@引用按出现顺序占
    ref_identity/ref_character_2，Resolver 按 ShotCast 重排，交叉覆盖会留下
    指向已撤角色的 ref_character_N，门禁再判 identity_reference_leak。

    修法：Resolver 是权威来源（PROP_BINDING_PLAN P0 语义），凡它产出的槽位族
    （scene / character / prop）就整体以它为准——先清空 base 里该类槽位，
    再写入 Resolver 的值。Resolver 完全没产出的族保留 base（工作流可能只有
    @引用可用，例如无 ref_scene 槽位的 H3 Ref2VA 场景降级）。
    """
    from app.services.ref_inject import is_character_slot, is_prop_slot, is_scene_slot

    resolved = manifest_to_media(manifest)
    merged = dict(base)
    families = (
        (is_scene_slot, [s for s in resolved if is_scene_slot(s)]),
        (is_character_slot, [s for s in resolved if is_character_slot(s)]),
        (is_prop_slot, [s for s in resolved if is_prop_slot(s)]),
    )
    for is_family, resolved_slots in families:
        if not resolved_slots:
            continue  # 该族 Resolver 无结论：保留 @引用结果，不误清
        for slot in [s for s in merged if is_family(s)]:
            merged.pop(slot, None)
        for slot in resolved_slots:
            merged[slot] = resolved[slot]
    return merged


def _resolve_media_file(file_path: str | None) -> Path | None:
    if not file_path:
        return None
    path = Path(file_path)
    if path.is_file():
        return path
    if not path.is_absolute():
        backend_root = Path(__file__).resolve().parents[2]
        candidate = backend_root / path
        if candidate.is_file():
            return candidate
    return None


@lru_cache(maxsize=256)
def _file_sha256(abs_path: str, size: int, mtime_ns: int) -> str:
    h = hashlib.sha256()
    with open(abs_path, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def reference_file_digest(file_path: str | None) -> str | None:
    resolved = _resolve_media_file(file_path)
    if resolved is None:
        return None
    try:
        st = resolved.stat()
        return _file_sha256(str(resolved), st.st_size, st.st_mtime_ns)
    except OSError:
        return None


def build_reference_fingerprint(db: Session, shot_id: str, project_id: str | None) -> dict:
    """生成当前镜头参考图快照（槽位、资产 id、文件内容摘要）。

    用于判断已生成分镜图的参考图是否在生成之后发生了变化：
    - 定妆图/场景基准图/道具锚定图被替换（asset_id / file_path 变化）
    - 同路径文件被原地覆盖（series library 同步），sha256 变化
    """
    manifest = resolve_shot_references(db, shot_id, project_id)
    slots = []
    for s in manifest.slots:
        slots.append({
            "slot": s.slot,
            "asset_id": s.asset_id,
            "asset_type": s.asset_type,
            "file_path": s.file_path,
            "sha256": reference_file_digest(s.file_path),
        })
    return {"version": 1, "shot_id": shot_id, "slots": slots}


def reference_fingerprint_changed(stored: dict | None, current: dict | None) -> bool:
    """对比生成时与当前参考图指纹；任一槽位资产或文件内容变化即视为过期。"""
    if not isinstance(stored, dict) or not isinstance(current, dict):
        return False
    old_slots = {
        s.get("slot"): s for s in stored.get("slots", []) if isinstance(s, dict)
    }
    new_slots = {
        s.get("slot"): s for s in current.get("slots", []) if isinstance(s, dict)
    }
    if set(old_slots) != set(new_slots):
        return True
    for slot, cur in new_slots.items():
        prev = old_slots.get(slot) or {}
        if prev.get("asset_id") != cur.get("asset_id"):
            return True
        prev_hash = prev.get("sha256")
        cur_hash = cur.get("sha256")
        if prev_hash and cur_hash:
            if prev_hash != cur_hash:
                return True
        elif prev.get("file_path") != cur.get("file_path"):
            return True
    return False
