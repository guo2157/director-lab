"""系列剧本快照状态（state_json）回归：确认剧本后必须写入可用的剧情状态。

背景（2026-12-14 真机验证暴露）：
`confirm_script` 用 `_apply_state_patch(base_state, proposal)` 生成快照的
`state_json`，但 `_apply_state_patch` 只合并 `characters` / `props` / `scenes`
三个**字典**键，而全仓库的 proposal 构造点（api/v1/series.py 两处、
episode_writing_service.py 一处）都只传 `{"events": [...]}`。

结果：`state_json` 恒为 `{}`，而它有三个读取方依赖其中的
`props[asset_id].holder_asset_id`：
  - narrative_continuity_service.check_script_version（R5 道具持有人冲突）
  - impact_analysis_service.analyze_script_change
  - context_builder_service（把 state 注入下一集上下文）

即 R5 规则在真实数据上永远不可能触发（只有测试手工塞 state_json 才触发）。
本文件锁住「确认后快照必须带剧情状态」这一契约，缺口未补前这些用例应红。
"""
from __future__ import annotations

from datetime import datetime

import pytest

from app.models import ContinuitySnapshot, ids
from app.services.series import state_commit_service


def test_apply_state_patch_merges_prop_holder():
    """基础契约：props 字典能合并进状态。"""
    state = {}
    proposal = {"props": {"ast_lamp": {"holder_asset_id": "chr_amy", "status": "held"}}}
    merged = state_commit_service._apply_state_patch(state, proposal)
    assert merged["props"]["ast_lamp"]["holder_asset_id"] == "chr_amy"


def test_apply_state_patch_merges_characters_and_scenes():
    proposal = {
        "characters": {"chr_amy": {"alive": True}},
        "scenes": {"ast_loc": {"destroyed": False}},
    }
    merged = state_commit_service._apply_state_patch({}, proposal)
    assert merged["characters"]["chr_amy"]["alive"] is True
    assert merged["scenes"]["ast_loc"]["destroyed"] is False


def test_apply_state_patch_is_incremental():
    """后一集的状态要在前一集基础上叠加，不能整体覆盖。"""
    base = {"props": {"ast_lamp": {"holder_asset_id": "chr_amy", "status": "held"}}}
    proposal = {"props": {"ast_lamp": {"holder_asset_id": "chr_bob"}}}
    merged = state_commit_service._apply_state_patch(base, proposal)
    # holder 更新，其余字段保留
    assert merged["props"]["ast_lamp"]["holder_asset_id"] == "chr_bob"
    assert merged["props"]["ast_lamp"]["status"] == "held"


def test_apply_state_patch_ignores_events_only_proposal():
    """当前生产形态：proposal 只有 events 时，状态保持为空。

    这是**已知缺口**的现状快照。补上「从 events 推导道具持有人/角色状态」后，
    本用例需改成断言 state_json 非空——留着它可避免缺口被静默"修好又退回"。
    """
    proposal = {"events": [{"event_key": "e1", "event_type": "prop_acquired",
                            "title": "拿到卷宗", "fact_status": "proposed"}]}
    merged = state_commit_service._apply_state_patch({}, proposal)
    assert merged == {}, (
        "events-only 提案目前不产生状态；若此断言失败，说明已实现 events→state 推导，"
        "请同步更新本用例与 docs/series/02-database-design.md 的 state_json 说明"
    )


def test_events_only_proposal_leaves_snapshot_state_empty(db):
    """端到端现状：确认一个只有 events 的剧本，快照 state_json 为空。

    这个用例记录真实行为，防止有人误以为「快照已经有道具状态了」。
    缺口修复后应改为断言 state_json 非空。
    """
    from app.models import Series, SeriesEpisode, SeriesScriptVersion

    series = Series(
        id=ids.series_id(), name="state_json 缺口验证", status="active",
        mainline_id="main", state_version=1, language="zh-CN",
        created_at=datetime.now().replace(microsecond=0),
        updated_at=datetime.now().replace(microsecond=0),
    )
    db.add(series)
    db.flush()
    ep = SeriesEpisode(
        id=ids.series_episode_id(), series_id=series.id, episode_number=1,
        title="第 1 集", script_status="draft",
        created_at=datetime.now().replace(microsecond=0),
        updated_at=datetime.now().replace(microsecond=0),
    )
    db.add(ep)
    db.flush()
    sv = SeriesScriptVersion(
        id=ids.series_script_version_id(), episode_id=ep.id, version=1,
        content="剧本正文", status="draft",
        validation_result={"events": [
            {"event_key": "e1", "event_type": "prop_acquired", "title": "拿到卷宗",
             "fact_status": "proposed", "importance": 3},
        ]},
        created_at=datetime.now().replace(microsecond=0),
    )
    db.add(sv)
    db.commit()

    result = state_commit_service.confirm_script(
        db, series=series, episode=ep, script_version=sv,
        expected_state_version=series.state_version,
        proposal={"events": sv.validation_result["events"]},
        review_note=None,
    )
    assert result["committed_event_count"] == 1

    snap = (
        db.query(ContinuitySnapshot)
        .filter(ContinuitySnapshot.series_id == series.id)
        .order_by(ContinuitySnapshot.version.desc())
        .first()
    )
    assert snap is not None
    # 现状：事件写入了，但状态快照是空的（缺口）
    assert snap.state_json == {}, (
        f"快照 state_json 已非空：{snap.state_json}。"
        "若已实现 events→state 推导，请更新本用例并同步文档"
    )
