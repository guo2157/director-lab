"""2026-12-15 连续集 3 集全流程实测暴露的三个 bug 回归。

1. `reference_slot_duplicate`：@引用链与 Reference Resolver 槽位分配不一致，
   `dict.update` 合并留下指向同一文件的孤儿槽位 → 批量 409 一镜不提交。
2. `invalid_reference`：`@` 引用贪婪正则吞并前缀同名实体
   （『老柯』是『老柯照相馆天台』前缀）→ 拼出不存在的名称。
3. `quality_check_failed` 误报：道具图 2 格宽小色块被判「混入人物」
   （在 tests/test_scene_cleanliness.py 单独覆盖）。
"""
import pytest
from sqlalchemy.orm import sessionmaker

from app.core.database import make_engine
from app.models import Base
from app.services.reference_resolver import ReferenceManifest, SlotSelection, merge_media
from app.services.ref_inject import extract_refs, extract_refs_resolved


# ---------------------------------------------------------------- bug 2：@引用吞并


KNOWN = ["老柯", "老柯照相馆天台", "老柯照相馆后巷", "双反相机", "陈屿"]


def test_extract_refs_greedy_swallows_prefixed_name():
    """先锁定旧行为：贪婪正则会把短名连同后文一起吞掉（这就是 bug 本身）。"""
    text = "参考资产：@老柯照相馆天台 @双反相机；@老柯站在天台边缘，@陈屿在后方。"
    assert extract_refs(text) == [
        "老柯照相馆天台", "双反相机", "老柯站在天台边缘", "陈屿在后方",
    ]


def test_extract_refs_resolved_prefers_longest_name():
    """最长优先匹配：短名前缀不再吞并，长名不丢失。"""
    text = "参考资产：@老柯照相馆天台 @双反相机；@老柯站在天台边缘，@陈屿在后方。"
    assert extract_refs_resolved(text, KNOWN) == [
        "老柯照相馆天台", "双反相机", "老柯", "陈屿",
    ]


def test_extract_refs_resolved_handles_adjacent_refs():
    """实测原样：`@老柯照相馆天台 @双反相机` 紧邻时旧正则拼出『双反相机的背带向上提』。"""
    text = "@老柯照相馆天台 @双反相机的背带向上提，人物在画面左侧。"
    assert "双反相机的背带向上提" in extract_refs(text)          # 旧行为（错）
    assert extract_refs_resolved(text, KNOWN) == ["老柯照相馆天台", "双反相机"]


def test_extract_refs_resolved_falls_back_without_known_names():
    """未提供实体名时保持原贪婪行为，不改变既有调用方语义。"""
    text = "@老柯照相馆天台 与 @陈屿"
    assert extract_refs_resolved(text, None) == extract_refs(text)
    assert extract_refs_resolved(text, []) == extract_refs(text)


def test_extract_refs_resolved_keeps_unknown_at_tokens_for_error_reporting():
    """未知 @token 必须保留，交 resolve_refs 报 422 invalid_reference。

    曾经写成「未知 token 跳过」——但那会让用户写错引用名时被静默忽略，
    参考图静默缺失（比报错更难排查）。2026-12-15 修正：未知名称用贪婪正则
    取出后照样放进结果，由 resolve_refs 校验时报错。
    """
    text = "@不存在的实体 站在 @陈屿 旁边"
    assert extract_refs_resolved(text, KNOWN) == ["不存在的实体", "陈屿"]


# ---------------------------------------------------------------- bug 1：槽位族合并


def _manifest(slots: list[tuple[str, str, str]]) -> ReferenceManifest:
    m = ReferenceManifest(shot_id="sht_x")
    for slot, asset_id, path in slots:
        m.slots.append(SlotSelection(
            slot=slot, asset_id=asset_id, asset_type="prop",
            file_path=path, source="anchor",
        ))
    return m


def test_merge_media_replaces_prop_family_wholesale():
    """实测 prj_9fe3cf559953 镜 7：@引用给 ref_prop=铁皮盒 / ref_prop_2=旧双反相机，
    Resolver 只认旧双反相机并放进 ref_prop。直接 update 会让 ref_prop 与 ref_prop_2
    指向同一文件 → reference_slot_duplicate 硬阻断。"""
    base = {
        "ref_scene": "scene.png",
        "ref_prop": "tin_box.png",
        "ref_prop_2": "camera.png",
    }
    manifest = _manifest([("ref_prop", "ast_cam", "camera.png")])
    merged = merge_media(base, manifest)
    assert merged["ref_prop"] == "camera.png"
    assert "ref_prop_2" not in merged          # 孤儿槽位被清掉
    assert merged["ref_scene"] == "scene.png"  # 其它族保留
    # 关键断言：没有两个槽位指向同一文件
    paths = [p for p in merged.values() if p]
    assert len(paths) == len(set(paths))


def test_merge_media_keeps_base_when_resolver_silent():
    """Resolver 对某族无结论时（如无 ref_scene 槽位的工作流）保留 @引用结果。"""
    base = {"ref_scene": "scene.png", "ref_prop": "prop.png"}
    merged = merge_media(base, _manifest([]))
    assert merged == base


def test_merge_media_replaces_character_family():
    """角色族同理：@引用按出现顺序占 ref_identity/ref_character_2，
    Resolver 按 ShotCast 重排，交叉覆盖会留下指向已撤角色的孤儿槽位。"""
    base = {"ref_identity": "a.png", "ref_character_2": "b.png"}
    manifest = _manifest([("ref_identity", "ast_b", "b.png")])
    merged = merge_media(base, manifest)
    assert merged == {"ref_identity": "b.png"}
    assert len([p for p in merged.values() if p]) == len(set(merged.values()))


def test_merge_media_does_not_touch_reserved_slots():
    """系统保留槽位（ref_image / ref_prev_frame）不属于任何族，不被清理。"""
    base = {"ref_image": "keyframe.png", "ref_prop": "p.png"}
    merged = merge_media(base, _manifest([("ref_prop", "ast_p", "p2.png")]))
    assert merged["ref_image"] == "keyframe.png"
    assert merged["ref_prop"] == "p2.png"
