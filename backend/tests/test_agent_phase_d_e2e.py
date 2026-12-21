"""Phase D D9：端到端验收（2026-12 起审核仅留痕，不再阻断生成）。

产品口径变更（AG-64）：审核记录、审核 API、review_* 表字段全部保留，
但审核结论不再作为生成的前置门禁。planner 不再插入 review_gate 步骤，
Worker 不再执行审核兜底（review_gate 模块已删除）。

覆盖场景（原 D9 十项的降级版）：
1. 开关开启、资产未审核 → 照常生成分镜图，计划中无 review_gate；
2. 页面审核接口仍可用（结论落库留痕），审核后继续生成；
3. 分镜图未审核时目标 clips 照常产出视频 Job；
4. 分镜图审核通过 → 视频生成完成；
5. 驳回角色不再触发 regenerate_asset，也不阻断后续生成；
6. 分镜图审核通过后角色被新版本替换 → 不再阻断视频，直接生成；
7. 绕过 Agent 直接调生成接口 → 入口不再 409，直接入队；
8. 存量项目（无 review_policy）与 Phase C 行为一致；
9. 项目中途开启开关 → 策略 API 仍返回影响评估，但不阻断生成；
10. 对话审核 → 对话不再返回 review 字段，目标仍推进到完成。

测试环境复用 Phase B/C：tmp 库 + media + render mock + agent_runtime_chat_enabled。
推进方式：直接调用 agent_runtime.run_agent_loop，Job 由测试代码逐个执行。
"""
from __future__ import annotations

import pytest

from datetime import datetime

from sqlalchemy import select

from app.models import Asset, Job, Scene, Shot, ids
from app.models.agent import AgentMessage
from app.worker.executor import execute_generate_job
from tests.test_agent_phase_b_e2e import _session, env  # noqa: F401
from tests.test_agent_phase_c_e2e import (
    _drive,
    _goals,
    _job_types,
    _last_reply,
    _media_dir,
    _run_goal,
    _seed,
    _spec,
)
from tests.test_agent_phase_d_runtime import (
    _all_steps,
    _approve_via_api,
    _assets,
    _latest_steps,
    _reviewable_assets,
    _set_policy,
)


# ── 本地工具 ──────────────────────────────────────────────────────────
def _current_assets(factory, project_id: str, asset_type: str | None = None) -> list[dict]:
    return [a for a in _assets(factory, project_id, asset_type) if a["validity"] == "current"]


def _shot_keyframe_job_count(factory, project_id: str) -> int:
    """镜头分镜图 Job 数（generate_keyframe 且 shot_id 非空；资产生成任务 shot_id 为空）。"""
    db = factory()
    try:
        return (
            db.query(Job)
            .filter(
                Job.project_id == project_id,
                Job.job_type == "generate_keyframe",
                Job.shot_id.isnot(None),
            )
            .count()
        )
    finally:
        db.close()


def _clip_job_count(factory, project_id: str) -> int:
    return _job_types(factory, project_id).count("generate_clip")


def _shots(factory, project_id: str) -> list[dict]:
    db = factory()
    try:
        rows = db.scalars(
            select(Shot)
            .join(Scene, Shot.scene_id == Scene.id)
            .where(Scene.project_id == project_id)
            .order_by(Shot.episode, Scene.seq, Shot.seq)
        ).all()
        return [{"id": s.id, "seq": s.seq, "episode": s.episode} for s in rows]
    finally:
        db.close()


def _chat(client, session_id: str, content: str) -> dict:
    response = client.post(
        f"/api/agent/sessions/{session_id}/chat", json={"content": content}
    )
    assert response.status_code == 200, response.text
    return response.json()


def _last_assistant(factory, session_id: str) -> dict:
    db = factory()
    try:
        row = db.scalars(
            select(AgentMessage)
            .where(AgentMessage.session_id == session_id, AgentMessage.role == "assistant")
            .order_by(AgentMessage.seq.desc())
        ).first()
        return {
            "content": row.content if row else "",
            "payload": dict(row.payload or {}),
        }
    finally:
        db.close()


def _goal_lifecycle(factory, session_id: str) -> str:
    goals = _goals(factory, session_id)
    return goals[-1]["lifecycle"] if goals else ""


def _waiting_review_step(factory, goal_id: str) -> dict | None:
    """降级后应恒为 None：planner 不再插入 review_gate 步骤。"""
    steps = _latest_steps(factory, goal_id)
    return next((s for s in steps if s["type"] == "review_gate"), None)


# ── 场景 ──────────────────────────────────────────────────────────────
def test_s4_assets_unreviewed(env):  # noqa: F811
    """开关开启、资产未审核：不再停在资产审核，分镜图照常生成到底。"""
    client, factory = env["client"], env["factory"]
    project_id = _seed(factory, characters=2, character_assets=0, shots=2)
    _set_policy(factory, project_id, asset_review=True, keyframe_review=True)
    session_id = _session(client, project_id)
    _run_goal(factory, project_id, session_id, "生成分镜图", _spec("keyframes"))
    _drive(factory, project_id)
    goal = _goals(factory, session_id)[-1]
    # 关键点：审核开关不再阻断，目标一路生成完成
    assert goal["lifecycle"] == "completed", _last_reply(factory, session_id)
    # 资产与镜头分镜图都已真实生成（2 个角色定妆图 + 2 个镜头分镜图）
    assert len(_current_assets(factory, project_id, "character")) == 2
    assert _shot_keyframe_job_count(factory, project_id) == 2
    # 计划里没有任何 review_gate 步骤
    assert _waiting_review_step(factory, goal["id"]) is None
    assert all(s["type"] != "review_gate" for s in _all_steps(factory, goal["id"]))
    # 但审核字段仍在：未审核即 review_status 为 None，可后续补审
    keyframes = _current_assets(factory, project_id, "keyframe")
    assert keyframes and all(a["review_status"] is None for a in keyframes)


def test_s5_assets_approved(env):  # noqa: F811
    """页面审核接口仍可用：结论落库留痕，且不影响生成结果。"""
    client, factory = env["client"], env["factory"]
    project_id = _seed(factory, characters=2, character_assets=0, shots=2)
    _set_policy(factory, project_id, asset_review=True, keyframe_review=True)
    session_id = _session(client, project_id)
    _run_goal(factory, project_id, session_id, "生成分镜图", _spec("keyframes"))
    _drive(factory, project_id)
    # 审核接口对当前资产逐个通过（审核能力本身保留）
    reviewable = _reviewable_assets(factory, project_id)
    assert len(reviewable) >= 3  # 2 个角色定妆图 + 1 个场景基准图
    for asset in reviewable:
        _approve_via_api(client, project_id, asset)
    approved = [a for a in _assets(factory, project_id) if a["asset_type"] == "character"]
    assert approved and all(a["review_status"] == "approved" for a in approved)
    # 审核与否都不改变生成结果
    _drive(factory, project_id)
    goal = _goals(factory, session_id)[-1]
    assert goal["lifecycle"] == "completed", _last_reply(factory, session_id)
    assert _shot_keyframe_job_count(factory, project_id) == 2
    assert all(s["type"] != "review_gate" for s in _all_steps(factory, goal["id"]))


def test_s6_keyframes_unreviewed(env):  # noqa: F811
    """分镜图未审核时，目标 clips 照常产出视频 Job。"""
    client, factory = env["client"], env["factory"]
    project_id = _seed(factory, characters=1, character_assets=1, shots=2, keyframes=2)
    _set_policy(factory, project_id, asset_review=False, keyframe_review=True)
    session_id = _session(client, project_id)
    _run_goal(factory, project_id, session_id, "生成分镜视频", _spec("clips"))
    _drive(factory, project_id)
    goal = _goals(factory, session_id)[-1]
    assert goal["lifecycle"] == "completed", _last_reply(factory, session_id)
    # 分镜图全部未审核，但视频照常生成
    assert all(a["review_status"] is None for a in _current_assets(factory, project_id, "keyframe"))
    assert _clip_job_count(factory, project_id) == 2
    assert _waiting_review_step(factory, goal["id"]) is None


def test_s7_keyframes_approved(env):  # noqa: F811
    """分镜图审核通过 → 视频生成 → 完成。"""
    client, factory = env["client"], env["factory"]
    project_id = _seed(factory, characters=1, character_assets=1, shots=2, keyframes=2)
    _set_policy(factory, project_id, asset_review=False, keyframe_review=True)
    session_id = _session(client, project_id)
    for asset in _current_assets(factory, project_id, "keyframe"):
        _approve_via_api(client, project_id, asset)
    _run_goal(factory, project_id, session_id, "生成分镜视频", _spec("clips"))
    _drive(factory, project_id)
    goal = _goals(factory, session_id)[-1]
    assert goal["lifecycle"] == "completed", _last_reply(factory, session_id)
    assert _clip_job_count(factory, project_id) == 2
    assert "分镜视频 2/2" in _last_assistant(factory, session_id)["content"]


def test_s16_reject(env):  # noqa: F811
    """驳回角色：结论留痕，但不再触发 regenerate_asset，也不阻断生成。"""
    client, factory = env["client"], env["factory"]
    project_id = _seed(factory, characters=2, character_assets=2, shots=1)
    _set_policy(factory, project_id, asset_review=True, keyframe_review=False)
    session_id = _session(client, project_id)
    target = _current_assets(factory, project_id, "character")[0]
    response = client.post(
        f"/api/projects/{project_id}/assets/{target['id']}/review",
        json={"action": "reject", "comment": "脸太老了", "expected_version": target["version"]},
    )
    assert response.status_code == 200, response.text
    refreshed = {a["id"]: a for a in _assets(factory, project_id)}
    # 驳回结论真实落库（留痕能力保留）
    assert refreshed[target["id"]]["review_status"] == "rejected"
    # 目标照常推进完成
    _run_goal(factory, project_id, session_id, "生成分镜图", _spec("keyframes"))
    _drive(factory, project_id)
    goal = _goals(factory, session_id)[-1]
    assert goal["lifecycle"] == "completed", _last_reply(factory, session_id)
    assert _shot_keyframe_job_count(factory, project_id) == 1
    # 不再自动产生 regenerate_asset 重做步骤
    steps = _all_steps(factory, goal["id"])
    assert not [s for s in steps if s["tool"] == "regenerate_asset"]
    assert all(s["type"] != "review_gate" for s in steps)


def test_s17_version_changed(env):  # noqa: F811
    """分镜图审核通过后角色被新版本替换：不再判过期阻断视频，直接生成。"""
    client, factory = env["client"], env["factory"]
    project_id = _seed(factory, characters=1, character_assets=1, shots=1, keyframes=1)
    _set_policy(factory, project_id, asset_review=False, keyframe_review=True)
    shot = _shots(factory, project_id)[0]
    char_asset = _current_assets(factory, project_id, "character")[0]
    keyframe = _current_assets(factory, project_id, "keyframe")[0]
    # 镜头绑定角色定妆图，再审核通过分镜图（review_refs 记录该参考资产）
    response = client.post(
        f"/api/shots/{shot['id']}/assets",
        json={"asset_id": char_asset["id"], "role": "reference"},
    )
    assert response.status_code == 201, response.text
    _approve_via_api(client, project_id, keyframe)
    db = factory()
    try:
        assert db.get(Asset, keyframe["id"]).review_refs == {"asset_ids": [char_asset["id"]]}
    finally:
        db.close()
    # 资产库重新生成并采用新版本角色：旧行 superseded，新行 current
    db = factory()
    try:
        old = db.get(Asset, char_asset["id"])
        name = f"d9_char_v2_{ids.asset_id()}.png"
        (_media_dir() / name).write_bytes(b"x")
        candidate = Asset(
            id=ids.asset_id(),
            project_id=project_id,
            asset_type="character",
            name=old.name,
            version=old.version + 1,
            file_path=name,
            validity="candidate",
            updated_at=datetime.now(),
        )
        db.add(candidate)
        db.commit()
        candidate_id = candidate.id
    finally:
        db.close()
    response = client.post(f"/api/assets/{candidate_id}/adopt")
    assert response.status_code == 200, response.text
    db = factory()
    try:
        assert db.get(Asset, char_asset["id"]).validity == "superseded"
        assert db.get(Asset, candidate_id).validity == "current"
    finally:
        db.close()
    # 参考资产已被替换，但审核过期不再阻断视频生成
    session_id = _session(client, project_id)
    _run_goal(factory, project_id, session_id, "生成分镜视频", _spec("clips"))
    _drive(factory, project_id)
    goal = _goals(factory, session_id)[-1]
    assert goal["lifecycle"] == "completed", _last_reply(factory, session_id)
    assert _clip_job_count(factory, project_id) == 1
    assert all(s["type"] != "review_gate" for s in _all_steps(factory, goal["id"]))


def test_bypass_api_allowed(env):  # noqa: F811
    """绕过 Agent 直接调生成 / 重试接口：入口不再 409，也不再被 Worker 审核兜底判失败。"""
    client, factory = env["client"], env["factory"]
    project_id = _seed(factory, characters=1, character_assets=1, shots=1, keyframes=1)
    _set_policy(factory, project_id, asset_review=True, keyframe_review=True)
    shot = _shots(factory, project_id)[0]
    # 1) 资产未审核也能直接生成分镜图（原 409 已放开）
    response = client.post(
        f"/api/shots/{shot['id']}/generate", json={"target": "keyframe"}
    )
    assert response.status_code == 202, response.text
    # 2) 分镜图未审核也能直接生成视频（原 keyframe_not_ready 已放开审核维度）
    response = client.post(f"/api/shots/{shot['id']}/generate", json={"target": "clip"})
    assert response.status_code == 202, response.text
    # 先把已入队任务执行完，避免同目标在途任务触发 job_in_flight（与审核无关的既有约束）
    _drive(factory, project_id)
    # 3) 手工造一个失败视频任务再重试：执行不再被 review_gate_blocked 拦截
    now = datetime.now()
    db = factory()
    try:
        failed = Job(
            id=ids.job_id(),
            project_id=project_id,
            shot_id=shot["id"],
            job_type="generate_clip",
            status="failed",
            attempts=1,
            error_code="worker_lost",
            error_msg="模拟失败",
            created_at=now,
            finished_at=now,
        )
        db.add(failed)
        db.commit()
        failed_id = failed.id
    finally:
        db.close()
    response = client.post(f"/api/jobs/{failed_id}/retry")
    assert response.status_code == 201, response.text
    retried_id = response.json()["id"]
    outcome = execute_generate_job(retried_id)
    assert outcome.get("reason") != "review_gate_blocked", outcome
    db = factory()
    try:
        assert db.get(Job, retried_id).error_code != "review_gate_blocked"
    finally:
        db.close()


def test_legacy_project_unchanged(env):  # noqa: F811
    """存量项目（settings 无 review_policy）与 Phase C 的部分完成场景结果一致。"""
    client, factory = env["client"], env["factory"]
    project_id = _seed(
        factory, characters=3, character_assets=3, shots=2, keyframes=2,
        workflows=("image", "video"),
    )
    session_id = _session(client, project_id)
    before = _job_types(factory, project_id)
    _run_goal(factory, project_id, session_id, "生成分镜视频", _spec("clips"))
    _drive(factory, project_id)
    goal = _goals(factory, session_id)[-1]
    assert goal["lifecycle"] == "completed", _last_reply(factory, session_id)
    added = _job_types(factory, project_id)[len(before):]
    assert added == ["generate_clip", "generate_clip"]
    assert "分镜视频 2/2" in _last_reply(factory, session_id)
    # 计划里没有任何审核步骤（与 Phase C 一致）
    assert all(s["type"] != "review_gate" for s in _all_steps(factory, goal["id"]))


def test_enable_policy_mid_project(env):  # noqa: F811
    """项目中途开启开关：策略 API 仍返回影响评估，但不阻断后续生成。"""
    client, factory = env["client"], env["factory"]
    project_id = _seed(factory, characters=2, character_assets=2, shots=2, keyframes=2)
    # 先按关闭状态跑完分镜图
    first_session = _session(client, project_id)
    _run_goal(factory, project_id, first_session, "生成分镜图", _spec("keyframes"))
    _drive(factory, project_id)
    assert _goal_lifecycle(factory, first_session) == "completed"
    # 未确认时只返回影响数量，不落开关
    response = client.put(
        f"/api/projects/{project_id}/review-policy",
        json={"asset_review": True, "keyframe_review": True},
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["requires_confirm"] is True
    assert body["impact"] == {"pending_assets": 3, "pending_keyframes": 2}
    assert body["review_policy"] == {"asset_review": False, "keyframe_review": False}
    response = client.put(
        f"/api/projects/{project_id}/review-policy",
        json={"asset_review": True, "keyframe_review": True, "confirm": True},
    )
    assert response.status_code == 200, response.text
    assert response.json()["requires_confirm"] is False
    assert response.json()["review_policy"] == {
        "asset_review": True,
        "keyframe_review": True,
    }
    # 开关开启后继续生成：不再被「待审核」阻断
    session_id = _session(client, project_id)
    _run_goal(factory, project_id, session_id, "生成分镜视频", _spec("clips"))
    _drive(factory, project_id)
    goal = _goals(factory, session_id)[-1]
    assert goal["lifecycle"] == "completed", _last_reply(factory, session_id)
    assert _clip_job_count(factory, project_id) == 2
    assert _waiting_review_step(factory, goal["id"]) is None


def test_chat_review_flow(env, monkeypatch):  # noqa: F811
    """对话审核：对话不再返回 review 字段，目标仍可推进到完成。"""
    import app.services.intent_router as ir_mod
    from app.services.intent_router import IntentResult

    def _classify(content, **kwargs):
        if "分镜图" in content:
            return IntentResult(
                "generate_request", "测试桩：批量生成", goal="批量生成",
                subcategory="shot.regenerate", risk_level="medium",
                confidence=1.0, source="test_stub",
            )
        return IntentResult(
            "query", "测试桩：普通对话", risk_level="low", confidence=1.0, source="test_stub"
        )

    monkeypatch.setattr(ir_mod, "classify_intent", _classify)
    client, factory = env["client"], env["factory"]
    project_id = _seed(factory, characters=2, character_assets=2, shots=2)
    _set_policy(factory, project_id, asset_review=True, keyframe_review=True)
    session_id = _session(client, project_id)
    # 1. 目标分镜图：等待生成审批，但不再附带 review 审核载荷
    _chat(client, session_id, "做完这个项目的分镜图")
    payload = _last_assistant(factory, session_id)["payload"]
    assert payload.get("lifecycle_state") == "waiting_approval", payload
    assert payload.get("review") is None, payload
    assert payload.get("review_applied") is None, payload
    # 2. 对话里的审核语句不再产生 review_applied（审核不参与推进）
    for text in ("都通过", "第 2 镜重画"):
        _chat(client, session_id, text)
        reply = _last_assistant(factory, session_id)["payload"]
        assert reply.get("review") is None, reply
        assert reply.get("review_applied") is None, reply
    # 3. 执行待办 Job 后目标推进到完成
    _drive(factory, project_id)
    goal = _goals(factory, session_id)[-1]
    assert goal["lifecycle"] in ("completed", "waiting_approval"), _last_reply(
        factory, session_id
    )
    assert all(s["type"] != "review_gate" for s in _all_steps(factory, goal["id"]))


@pytest.fixture(params=["v1", "v2"], autouse=True)
def _chat_pipeline_mode(request, monkeypatch):
    """RS3b/RS4：同一批端到端用例在 v1/v2 两种管线下各跑一遍。"""
    from app.core.config import clear_settings_cache

    if request.param == "v2":
        monkeypatch.setenv("DLAB_AGENT_CHAT_PIPELINE_V2", "true")
    else:
        monkeypatch.delenv("DLAB_AGENT_CHAT_PIPELINE_V2", raising=False)
    clear_settings_cache()
    yield request.param
    clear_settings_cache()
