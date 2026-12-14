"""系列剧本快照状态（state_json）回归：确认剧本后必须写入可用的剧情状态。

背景（2026-12-14 真机验证发现并修复）：
`confirm_script` 用 `_apply_state_patch(base_state, proposal)` 生成快照
`state_json`，但修复前存在三处断链：

1. **格式不一致**：`_apply_state_patch` 按 dict 遍历 `props`，而
   `check_proposal` 的 R5 按 list 遍历 `props`。真实提案（list）被
   `isinstance(incoming, dict)` 静默跳过，`state_json` 恒为 `{}`，
   R5 拿不到 old_holder，规则在真实数据上不可达。
2. **无人生产状态**：三个 proposal 构造点都只传 `{"events": [...]}`，
   而 AI 提示词只要求输出 `props: [string]`（中文名称），从不输出 asset_id。
3. **剧情线推进只读不写**：`plot_thread_updates` 仅被影响分析读取，
   从不落到 PlotThread 表，状态永远停在 open。

修复：
- `_normalize_prop_items` 同时接受 list / dict，统一归一化为 list。
- 提示词新增 `state_changes`（带 asset_id 的结构化状态变更），
  `episode_writing_service._normalize_state_changes` 用上下文 assets 白名单
  过滤幻觉 ID，确认时由 `api/v1/series.py` 合入 proposal。
- `_apply_plot_thread_updates` 把 advance/resolve 落库，并写入快照
  `state_json["plot_threads"]`。

本文件锁住这些契约，防止缺口被静默退回。
"""
from __future__ import annotations

from datetime import datetime

from app.models import ContinuitySnapshot, PlotThread, ids
from app.services.series import episode_writing_service, state_commit_service


# ---------------- _apply_state_patch 合并语义 ----------------

def test_apply_state_patch_merges_prop_list():
    """list 格式（真实提案格式）必须能合并——修复前这里恒为空。"""
    proposal = {"props": [{"asset_id": "ast_lamp", "holder_asset_id": "chr_amy",
                           "status": "held"}]}
    merged = state_commit_service._apply_state_patch({}, proposal)
    assert merged["props"]["ast_lamp"]["holder_asset_id"] == "chr_amy"
    assert merged["props"]["ast_lamp"]["status"] == "held"
    # asset_id 只是定位键，不应写进状态体
    assert "asset_id" not in merged["props"]["ast_lamp"]


def test_apply_state_patch_merges_prop_dict():
    """dict 格式（旧内部格式）仍需兼容。"""
    proposal = {"props": {"ast_lamp": {"holder_asset_id": "chr_amy"}}}
    merged = state_commit_service._apply_state_patch({}, proposal)
    assert merged["props"]["ast_lamp"]["holder_asset_id"] == "chr_amy"


def test_apply_state_patch_merges_characters_and_scenes():
    proposal = {
        "characters": [{"asset_id": "chr_amy", "alive": True}],
        "scenes": [{"asset_id": "ast_loc", "status": "destroyed"}],
    }
    merged = state_commit_service._apply_state_patch({}, proposal)
    assert merged["characters"]["chr_amy"]["alive"] is True
    assert merged["scenes"]["ast_loc"]["status"] == "destroyed"


def test_apply_state_patch_is_incremental():
    """后一集状态要在前一集基础上叠加，不能整体覆盖。"""
    base = {"props": {"ast_lamp": {"holder_asset_id": "chr_amy", "status": "held"}}}
    proposal = {"props": [{"asset_id": "ast_lamp", "holder_asset_id": "chr_bob"}]}
    merged = state_commit_service._apply_state_patch(base, proposal)
    assert merged["props"]["ast_lamp"]["holder_asset_id"] == "chr_bob"
    assert merged["props"]["ast_lamp"]["status"] == "held"


def test_apply_state_patch_does_not_infer_from_events():
    """不从 events 自然语言猜 asset_id：按名称匹配会错配同名资产。"""
    proposal = {"events": [{"event_key": "e1", "event_type": "prop_acquired",
                            "title": "拿到卷宗", "fact_status": "proposed"}]}
    assert state_commit_service._apply_state_patch({}, proposal) == {}


def test_apply_state_patch_skips_item_without_asset_id():
    """缺 asset_id 的条目无法定位，跳过而不是崩溃。"""
    proposal = {"props": [{"holder_asset_id": "chr_amy"}, "junk", 123]}
    assert state_commit_service._apply_state_patch({}, proposal) == {}


# ---------------- R5 可达性（修复的核心验收点）----------------

def test_state_json_from_proposal_makes_r5_reachable(db):
    """确认后 state_json 带 props，R5 才能拿到 old_holder 并触发冲突。

    修复前 state_json 恒为 {}，R5 的 old_holder 永远取不到，规则不可达。
    """
    from app.services.series import narrative_continuity_service

    series, ep, sv = _seed(db)
    state_commit_service.confirm_script(
        db, series=series, episode=ep, script_version=sv,
        expected_state_version=series.state_version,
        proposal={"events": [], "props": [
            {"asset_id": "ast_lamp", "holder_asset_id": "chr_amy", "status": "held"}
        ]},
        review_note=None,
    )
    db.refresh(series)

    snap = _latest_snapshot(db, series.id)
    assert snap.state_json["props"]["ast_lamp"]["holder_asset_id"] == "chr_amy"

    # 第 2 集：同一道具换到 chr_bob → R5 必须报 conflict
    issues = narrative_continuity_service.check_proposal(
        db, series=series, episode=ep,
        proposal={"props": [{"asset_id": "ast_lamp", "holder_asset_id": "chr_bob"}]},
    )
    assert "prop_state_conflict" in {i["type"] for i in issues}


# ---------------- state_changes 白名单过滤 ----------------

def test_normalize_state_changes_filters_hallucinated_ids():
    """模型编造的 asset_id 必须被丢弃，不能污染快照。"""
    raw = {
        "props": [
            {"asset_id": "ast_real", "holder_asset_id": "chr_amy", "status": "held"},
            {"asset_id": "ast_hallucinated", "holder_asset_id": "chr_ghost"},
        ],
        "characters": [{"asset_id": "chr_amy", "alive": True}],
        "scenes": [{"asset_id": "ast_unknown", "status": "destroyed"}],
    }
    out = episode_writing_service._normalize_state_changes(
        raw, allowed_asset_ids={"ast_real", "chr_amy"}
    )
    assert [p["asset_id"] for p in out["props"]] == ["ast_real"]
    assert [c["asset_id"] for c in out["characters"]] == ["chr_amy"]
    assert out["scenes"] == []


def test_normalize_state_changes_handles_garbage():
    """非 dict 输入不炸，返回空结构。"""
    for bad in (None, [], "x", 123):
        out = episode_writing_service._normalize_state_changes(
            bad, allowed_asset_ids={"a"}
        )
        assert out == {"props": [], "characters": [], "scenes": []}


def test_context_asset_ids_collects_ids():
    ctx = {"assets": [{"asset_id": "a1"}, {"asset_id": "a2"}, {"x": 1}, "junk"]}
    assert episode_writing_service._context_asset_ids(ctx) == {"a1", "a2"}


def test_system_prompt_requires_state_changes():
    """提示词必须要求模型输出 state_changes 且只引用已知 asset_id。"""
    prompt = episode_writing_service.SYSTEM_PROMPT
    assert "state_changes" in prompt
    assert "禁止编造 ID" in prompt


# ---------------- plot_thread_updates 落库 ----------------

def test_normalize_plot_thread_updates_filters_bad_action():
    raw = [
        {"title": "失踪的钥匙", "action": "advance"},
        {"title": "另一条线", "action": "resolve", "note": "本集揭开"},
        {"title": "非法", "action": "delete"},
        {"action": "advance"},  # 缺 title
        "junk",
    ]
    out = episode_writing_service._normalize_plot_thread_updates(raw)
    assert [x["title"] for x in out] == ["失踪的钥匙", "另一条线"]
    assert out[1]["note"] == "本集揭开"


def test_plot_thread_updates_are_persisted_on_confirm(db):
    """确认剧本必须推进剧情线状态——修复前只读不写，状态永远停在 open。"""
    series, ep, sv = _seed(db)
    thread = PlotThread(
        id=ids.plot_thread_id(), series_id=series.id, title="失踪的钥匙",
        status="open", created_at=datetime.now().replace(microsecond=0),
    )
    db.add(thread)
    db.commit()

    sv.validation_result = {
        "events": [],
        "plot_thread_updates": [{"title": "失踪的钥匙", "action": "resolve",
                                 "note": "本集找到钥匙"}],
    }
    db.commit()

    state_commit_service.confirm_script(
        db, series=series, episode=ep, script_version=sv,
        expected_state_version=series.state_version,
        proposal={"events": []},
        review_note=None,
    )
    db.refresh(thread)
    assert thread.status == "resolved"
    assert thread.last_updated_episode_id == ep.id

    snap = _latest_snapshot(db, series.id)
    assert snap.state_json["plot_threads"][thread.id] == "resolved"


def test_resolve_is_monotonic(db):
    """已 resolved 的线不能被后续集数改写解决时点。"""
    series, ep, _sv = _seed(db)
    thread = PlotThread(
        id=ids.plot_thread_id(), series_id=series.id, title="已关闭的线",
        status="resolved", created_at=datetime.now().replace(microsecond=0),
    )
    db.add(thread)
    db.commit()
    first_episode = thread.last_updated_episode_id

    applied = state_commit_service._apply_plot_thread_updates(
        db, series=series, episode=ep,
        updates=[{"title": "已关闭的线", "action": "advance"}],
    )
    db.refresh(thread)
    assert thread.status == "resolved"                       # 不被拉回 in_progress
    assert thread.last_updated_episode_id == first_episode   # 时点未被改写
    assert applied[thread.id] == "resolved"


def test_advance_on_unknown_title_creates_thread(db):
    """advance 遇到未知 title = 本集首次提出，必须建线。

    早期「找不到一律跳过」过于保守：新系列还没有任何剧情线，AI 声明的线索
    会被全部丢弃（真机实测第 1 集输出 2 条 updates、库里 0 条）。
    """
    series, ep, _sv = _seed(db)
    applied = state_commit_service._apply_plot_thread_updates(
        db, series=series, episode=ep,
        updates=[{"title": "西厢上锁的门", "action": "advance",
                  "note": "本集确认门的存在"}],
    )
    assert len(applied) == 1
    thread = db.query(PlotThread).filter(PlotThread.series_id == series.id).one()
    assert thread.title == "西厢上锁的门"
    assert thread.status == "in_progress"
    assert thread.introduced_episode_id == ep.id
    assert thread.last_updated_episode_id == ep.id
    assert thread.description == "本集确认门的存在"
    assert applied[thread.id] == "in_progress"


def test_resolve_on_unknown_title_creates_nothing(db):
    """resolve 找不到目标线就跳过，绝不凭空造一条「已解决」的线。"""
    series, ep, _sv = _seed(db)
    applied = state_commit_service._apply_plot_thread_updates(
        db, series=series, episode=ep,
        updates=[{"title": "从未存在过的线", "action": "resolve"}],
    )
    assert applied == {}
    assert db.query(PlotThread).filter(PlotThread.series_id == series.id).count() == 0


def test_second_advance_reuses_same_thread(db):
    """同一 title 二次 advance 复用既有线，不重复建。"""
    series, ep, _sv = _seed(db)
    for _ in range(2):
        state_commit_service._apply_plot_thread_updates(
            db, series=series, episode=ep,
            updates=[{"title": "铜钥匙的来历", "action": "advance"}],
        )
    assert db.query(PlotThread).filter(PlotThread.series_id == series.id).count() == 1


# ---------------- 夹具 ----------------

def _latest_snapshot(db, series_id):
    return (
        db.query(ContinuitySnapshot)
        .filter(ContinuitySnapshot.series_id == series_id)
        .order_by(ContinuitySnapshot.version.desc())
        .first()
    )


def _seed(db):
    from app.models import Series, SeriesEpisode, SeriesScriptVersion

    now = datetime.now().replace(microsecond=0)
    series = Series(
        id=ids.series_id(), name="state_json 回归", status="active",
        mainline_id="main", state_version=1, language="zh-CN",
        created_at=now, updated_at=now,
    )
    db.add(series)
    db.flush()
    ep = SeriesEpisode(
        id=ids.series_episode_id(), series_id=series.id, episode_number=1,
        title="第 1 集", script_status="draft", created_at=now, updated_at=now,
    )
    db.add(ep)
    db.flush()
    sv = SeriesScriptVersion(
        id=ids.series_script_version_id(), episode_id=ep.id, version=1,
        content="剧本正文", status="draft", validation_result={"events": []},
        created_at=now,
    )
    db.add(sv)
    db.commit()
    return series, ep, sv


# ---------------- 上下文 assets 必须包含系列登记资产 ----------------

def test_context_assets_include_registered_series_assets(db):
    """系列登记的资产必须出现在上下文 assets 里（含 name）。

    修复前 `_series_assets` 只查 EpisodeAssetRef，新建系列还没有任何集引用时
    assets 恒为 []，AI 拿不到 asset_id，state_changes 只能输出空数组。
    """
    from app.models import Asset, Project, SeriesAsset
    from app.services.series import context_builder_service

    series, ep, _sv = _seed(db)
    now = datetime.now().replace(microsecond=0)
    # asset.project_id 有外键，必须先建真实项目
    proj = Project(
        id=ids.project_id(), name="上下文资产测试项目",
        aspect_ratio="9:16", creation_type="novel", status="draft",
        created_at=now, updated_at=now,
    )
    db.add(proj)
    db.flush()
    # 直接挂一个已登记资产（不产生 EpisodeAssetRef）
    prop = Asset(
        id=ids.asset_id(), project_id=proj.id, asset_type="prop",
        name="铜钥匙", version=1, validity="current", ref_count=0, locked=False,
        updated_at=now,
    )
    db.add(prop)
    db.flush()
    db.add(SeriesAsset(
        id=ids.series_asset_id(), series_id=series.id, asset_id=prop.id,
        created_at=datetime.now().replace(microsecond=0),
    ))
    db.commit()

    assets = context_builder_service._series_assets(db, series.id)
    assert len(assets) == 1
    assert assets[0]["asset_id"] == prop.id
    # name 必须给出，模型才能把「铜钥匙」对齐到稳定 ID
    assert assets[0]["name"] == "铜钥匙"
    assert assets[0]["asset_type"] == "prop"


def test_context_assets_empty_when_nothing_registered(db):
    """未登记资产时返回空列表，不报错。"""
    from app.services.series import context_builder_service

    series, _ep, _sv = _seed(db)
    assert context_builder_service._series_assets(db, series.id) == []
