"""系列资产匹配：提案名与项目实体名的宽松匹配回归。

2026-12-15 连续集实测暴露：系列资产提案的候选名与单集项目实体名常只差
分隔符或前缀，`_entity_by_name` / `_asset_by_name` 用精确 `==` 匹配时
全部判为「本集还没有可挂接的项目资产」（series_asset_project_asset_missing），
14 条提案卡死，公共资产页显示 0 个已确认。

实测差异：
  提案 `老柯照相馆·暗房`  vs 项目 `照相馆暗房`      （提案多了「老柯」前缀）
  提案 `老柯照相馆·后巷`  vs 项目 `老柯照相馆后巷`   （提案多了 `·`）

修复要点：
1. 剥掉分隔符后再比较（`normalize_name` 只处理大小写/全半角/空白，不动 `·`）
2. 双向包含（提案名可能是项目名扩展，反之亦然）
3. **只在唯一命中时采纳** —— 多个候选必须视为未匹配，否则
   `老柯照相馆·暗房` 会被错挂到 `老柯照相馆·柜台`
"""
import pytest

from app.services.series.asset_matching_service import (
    _loose_containment_ok,
    _strip_separators,
)


# ---------------------------------------------------------------- 分隔符剥离


@pytest.mark.parametrize(
    "raw,expected",
    [
        ("老柯照相馆·暗房", "老柯照相馆暗房"),
        ("老柯照相馆·柜台（日）", "老柯照相馆柜台日"),
        ("老柯照相馆-后巷", "老柯照相馆后巷"),
        ("老柯照相馆_天台", "老柯照相馆天台"),
        ("《铁皮盒》", "铁皮盒"),
        ("相机（老柯在暗房修的）", "相机老柯在暗房修的"),
        ("A/B 两用", "AB 两用"),   # 只剥分隔符，不压缩空格（normalize_name 才管空白）
        ("", ""),
        (None, ""),
    ],
)
def test_strip_separators(raw, expected):
    assert _strip_separators(raw) == expected


def test_strip_separators_keeps_meaningful_chars():
    """只剥分隔符，不能把有意义的字符（数字/汉字/字母）也吃掉。"""
    assert _strip_separators("陈屿2号") == "陈屿2号"
    assert _strip_separators("第3集") == "第3集"


# ---------------------------------------------------------------- 匹配语义


def _match(proposal_name: str, project_names: list[str]) -> str | None:
    """复刻 `_entity_by_name` 的匹配判定：完全相等优先，再唯一包含。"""
    target = _strip_separators(proposal_name)
    if not target:
        return None
    for n in project_names:
        if _strip_separators(n) == target:
            return n
    hits = [
        n for n in project_names if _loose_containment_ok(_strip_separators(n), target)
    ]
    return hits[0] if len(hits) == 1 else None


def test_kinship_qualifier_does_not_match_the_qualified_person():
    """『苏莞的爸爸』不是『苏莞』：带「的」的限定语不能挂到被限定人身上。

    实测事故：父亲卡片拿到了苏莞的 portrait_asset_id，显示成年轻女性。
    """
    project = ["老柯", "苏父", "苏莞", "陈屿"]
    assert _match("苏莞的爸爸", project) is None
    assert _match("老柯的儿子", project) is None


def test_qualified_name_is_not_matched_backwards():
    """反向同理：项目里只有『苏莞的爸爸』时，提案『苏莞』不能挂过去。"""
    assert _match("苏莞", ["苏莞的爸爸"]) is None


def test_kinship_name_still_matches_exact_entity():
    """项目里确有同名实体时照常精确命中。"""
    assert _match("苏莞的爸爸", ["苏莞", "苏莞的爸爸"]) == "苏莞的爸爸"


def test_prefix_extension_matches():
    """提案多了「老柯」前缀 → 唯一命中项目里的「照相馆暗房」。"""
    assert _match("老柯照相馆·暗房", ["照相馆暗房", "照相馆柜台"]) == "照相馆暗房"


def test_separator_only_difference_matches():
    """只差一个 `·` → 命中。"""
    assert _match("老柯照相馆·后巷", ["老柯照相馆后巷", "老柯照相馆天台"]) == "老柯照相馆后巷"


def test_ambiguous_candidates_do_not_match():
    """多个候选都包含目标时不能瞎猜 —— 暗房/柜台/后巷/天台互相包含。"""
    project = ["老柯照相馆暗房", "老柯照相馆柜台", "老柯照相馆后巷", "老柯照相馆天台"]
    # 「老柯照相馆」是这四个的公共前缀 → 4 个命中，必须判未匹配
    assert _match("老柯照相馆", project) is None
    # 但带上具体后缀就唯一了
    assert _match("老柯照相馆·暗房", project) == "老柯照相馆暗房"


def test_no_candidate_returns_none():
    """项目里真的没有这个资产 → 未匹配（对应 series_asset_project_asset_missing）。"""
    assert _match("显影盘与药水", ["显影底片", "铁皮盒"]) is None
    assert _match("白布", ["显影底片", "铁皮盒"]) is None


def test_exact_name_still_wins():
    """精确同名优先于宽松匹配（宽松只作为兜底）。"""
    assert _match("铁皮盒", ["铁皮盒", "铁皮盒盖子"]) == "铁皮盒"
