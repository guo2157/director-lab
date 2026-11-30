"""Phase D D9：端到端验收门禁（审核全链路）。

覆盖 D9 提示词的 10 个场景：
1. 开关开启，资产未审核 → 停在资产审核，不产生分镜图 Job；
2. 页面审核全部通过 → 自动进入分镜图生成 → 停在分镜图审核；
3. 分镜图未审核时目标 clips 不产生视频 Job；
4. 分镜图审核通过 → 视频生成完成；
5. 驳回角色 → regenerate_asset 审批 → 执行 → 重新审核通过 → 继续；
6. 分镜图审核通过后角色被新版本替换 → 审核过期 → 视频阻断 → 保留并重新审核 → 继续；
7. 绕过 Agent 直接调生成 / 重试接口 → 入口 409 或 Worker 阶段失败；
8. 存量项目（无 review_policy）与 Phase C 行为一致；
9. 项目进行到一半开启开关 → 已有资产变待审核 → 下一步阻断并列出待审项；
10. 全程通过对话完成审核（「都通过」「第 2 镜重画」）。

测试环境复用 Phase B/C：tmp 库 + media + render mock + agent_runtime_chat_enabled。
推进方式：直接调用 agent_runtime.run_agent_loop，Job 由测试代码逐个执行。
"""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import select

from app.models import Asset, Job, Scene, Shot, ids
from app.models.agent import AgentMessage
from app.services.agent_resume import process_marked, sweep
from app.worker.executor import execute_generate_job
from tests.test_agent_phase_b_e2e import _session, env  # noqa: F401
from tests.test_agent_phase_c_e2e import (
    _drive,
    _goals,
    _job_types,
    _last_reply,
    _media_dir,
    _pending_confirmations,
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
    steps = _latest_steps(factory, goal_id)
    return next((s for s in steps if s["type"] == "review_gate"), None)


# ── 场景 ──────────────────────────────────────────────────────────────


def test_s4_assets_unreviewed(env):  # noqa: F811
    """新项目开关开启，目标 keyframes：资产生成完成后停在资产审核，不建分镜图 Job。"""
    client, factory = env["client"], env["factory"]
    project_id = _seed(factory, characters=2, character_assets=0, shots=2)
    _set_policy(factory, project_id, asset_review=True, keyframe_review=True)
    session_id = _session(client, project_id)

    _run_goal(factory, project_id, session_id, "生成分镜图", _spec("keyframes"))
    _drive(factory, project_id)

    goal = _goals(factory, session_id)[-1]
    assert goal["lifecycle"] == "waiting_approval", _last_reply(factory, session_id)

    # 资产已真实生成（2 个角色定妆图）
    assert len(_current_assets(factory, project_id, "character")) == 2
    # 没有创建任何镜头分镜图 Job
    assert _shot_keyframe_job_count(factory, project_id) == 0

    step = _waiting_review_step(factory, goal["id"])
    assert step is not None
    assert step["args"]["stage"] == "assets"
    assert len(step["args"]["review_targets"]) == 3  # 2 个角色定妆图 + 1 个场景基准图


def test_s5_assets_approved(env):  # noqa: F811
    """页面审核全部通过 → 自动进入分镜图生成 → 分镜图完成后停在分镜图审核。"""
    client, factory = env["client"], env["factory"]
    project_id = _seed(factory, characters=2, character_assets=0, shots=2)
    _set_policy(factory, project_id, asset_review=True, keyframe_review=True)
    session_id = _session(client, project_id)

    _run_goal(factory, project_id, session_id, "生成分镜图", _spec("keyframes"))
    _drive(factory, project_id)
    goal = _goals(factory, session_id)[-1]
    assert goal["lifecycle"] == "waiting_approval"

    # 页面审核接口全部通过
    for asset in _reviewable_assets(factory, project_id):
        _approve_via_api(client, project_id, asset)
    _drive(factory, project_id)

    goal = _goals(factory, session_id)[-1]
    assert goal["lifecycle"] == "waiting_approval", _last_reply(factory, session_id)
    assert _shot_keyframe_job_count(factory, project_id) == 2
    keyframes = _current_assets(factory, project_id, "keyframe")
    assert len(keyframes) == 2
    assert all(a["review_status"] is None for a in keyframes)

    step = _waiting_review_step(factory, goal["id"])
    assert step is not None
    assert step["args"]["stage"] == "keyframes"


def test_s6_keyframes_unreviewed(env):  # noqa: F811
    """分镜图未审核时，目标 clips 不产生任何视频 Job。"""
    client, factory = env["client"], env["factory"]
    project_id = _seed(factory, characters=1, character_assets=1, shots=2, keyframes=2)
    _set_policy(factory, project_id, asset_review=False, keyframe_review=True)
    session_id = _session(client, project_id)

    result = _run_goal(factory, project_id, session_id, "生成分镜视频", _spec("clips"))

    goal = _goals(factory, session_id)[-1]
    assert goal["lifecycle"] == "waiting_approval", result.message
    assert "待审核" in result.message
    assert _clip_job_count(factory, project_id) == 0

    step = _waiting_review_step(factory, goal["id"])
    assert step is not None
    assert step["args"]["stage"] == "keyframes"


def test_s7_keyframes_approved(env):  # noqa: F811
    """分镜图审核通过 → 视频生成 → 完成。"""
    client, factory = env["client"], env["factory"]
    project_id = _seed(factory, characters=1, character_assets=1, shots=2, keyframes=2)
    _set_policy(factory, project_id, asset_review=False, keyframe_review=True)
    session_id = _session(client, project_id)

    _run_goal(factory, project_id, session_id, "生成分镜视频", _spec("clips"))
    assert _goals(factory, session_id)[-1]["lifecycle"] == "waiting_approval"

    for asset in _current_assets(factory, project_id, "keyframe"):
        _approve_via_api(client, project_id, asset)
    _drive(factory, project_id)

    goal = _goals(factory, session_id)[-1]
    assert goal["lifecycle"] == "completed", _last_reply(factory, session_id)
    assert _clip_job_count(factory, project_id) == 2
    assert "分镜视频 2/2" in _last_assistant(factory, session_id)["content"]


def test_s16_reject(env):  # noqa: F811
    """驳回角色 → regenerate_asset 审批 → 执行 → 重新审核通过 → 继续。"""
    client, factory = env["client"], env["factory"]
    project_id = _seed(factory, characters=2, character_assets=2, shots=1)
    _set_policy(factory, project_id, asset_review=True, keyframe_review=False)
    session_id = _session(client, project_id)

    _run_goal(factory, project_id, session_id, "生成分镜图", _spec("keyframes"))
    goal = _goals(factory, session_id)[-1]
    assert goal["lifecycle"] == "waiting_approval"

    target = _current_assets(factory, project_id, "character")[0]
    response = client.post(
        f"/api/projects/{project_id}/assets/{target['id']}/review",
        json={"action": "reject", "comment": "脸太老了", "expected_version": target["version"]},
    )
    assert response.status_code == 200, response.text

    # 驳回被唤醒：重规划出 regenerate_asset 审批步骤
    sweep(factory)
    process_marked(factory)
    plan = _latest_steps(factory, goal["id"])
    regen = [s for s in plan if s["tool"] == "regenerate_asset"]
    assert regen, plan

    # 批准并执行重新生成
    _drive(factory, project_id)

    goal = _goals(factory, session_id)[-1]
    assert goal["lifecycle"] == "waiting_approval", _last_reply(factory, session_id)
    refreshed = {a["id"]: a for a in _assets(factory, project_id)}
    # 资产级重新生成原地覆盖文件，审核结论被清空，需要重新审核
    assert refreshed[target["id"]]["review_status"] is None
    step = _waiting_review_step(factory, goal["id"])
    assert step is not None and step["args"]["stage"] == "assets"

    # 再次审核通过 → 继续（目标 keyframes，keyframe_review 关闭）
    for asset in _reviewable_assets(factory, project_id):
        _approve_via_api(client, project_id, asset)
    _drive(factory, project_id)

    goal = _goals(factory, session_id)[-1]
    assert goal["lifecycle"] == "completed", _last_reply(factory, session_id)
    assert _shot_keyframe_job_count(factory, project_id) == 1


def test_s17_version_changed(env):  # noqa: F811
    """分镜图审核通过后角色被新版本替换 → stale → 阻断视频 → 保留并重新审核 → 继续。"""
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

    # 目标 clips：分镜图审核过期 → 不自动重做，给出「保留 / 重新生成」两个选项
    session_id = _session(client, project_id)
    result = _run_goal(factory, project_id, session_id, "生成分镜视频", _spec("clips"))
    assert result.status == "waiting_user", result.message
    assert "审核已过期" in result.message
    assert "保留" in result.message and "重新生成" in result.message
    assert _clip_job_count(factory, project_id) == 0

    # 选择保留：重新审核通过 → review_refs 刷新为当前版本 → 过期消除
    _approve_via_api(client, project_id, keyframe)
    db = factory()
    try:
        assert db.get(Asset, keyframe["id"]).review_refs == {"asset_ids": [candidate_id]}
    finally:
        db.close()

    session_id = _session(client, project_id)
    _run_goal(factory, project_id, session_id, "生成分镜视频", _spec("clips"))
    _drive(factory, project_id)

    goal = _goals(factory, session_id)[-1]
    assert goal["lifecycle"] == "completed", _last_reply(factory, session_id)
    assert _clip_job_count(factory, project_id) == 1


def test_bypass_api_blocked(env):  # noqa: F811
    """绕过 Agent 直接调分镜图 / 视频生成与 jobs 重试，全部被审核门禁拒绝。"""
    client, factory = env["client"], env["factory"]
    project_id = _seed(factory, characters=1, character_assets=1, shots=1, keyframes=1)
    _set_policy(factory, project_id, asset_review=True, keyframe_review=True)
    shot = _shots(factory, project_id)[0]

    # 1) 直接生成分镜图：资产未审核 → 409
    response = client.post(
        f"/api/shots/{shot['id']}/generate", json={"target": "keyframe"}
    )
    assert response.status_code == 409, response.text
    assert response.json()["detail"]["code"] in (
        "assets_pending_review",
        "asset_pending_review",
    )

    # 资产审核通过后，2) 直接生成视频：分镜图未审核 → 409
    for asset in _reviewable_assets(factory, project_id):
        if asset["asset_type"] != "keyframe":
            _approve_via_api(client, project_id, asset)
    response = client.post(
        f"/api/shots/{shot['id']}/generate", json={"target": "clip"}
    )
    assert response.status_code == 409, response.text
    assert response.json()["detail"]["code"] == "keyframe_not_ready"

    # 3) 手工造一个失败视频任务再重试：入口允许，Worker 阶段兜底失败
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
    assert outcome["ok"] is False
    assert outcome["reason"] == "review_gate_blocked"

    db = factory()
    try:
        job = db.get(Job, retried_id)
        assert job.status == "failed"
        assert job.error_code == "review_gate_blocked"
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
    """项目中途开启开关（confirm=true）→ 已有资产变待审核 → 下一步阻断并列出待审项。"""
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

    # 下一步被阻断，回复列出待审项
    session_id = _session(client, project_id)
    result = _run_goal(factory, project_id, session_id, "生成分镜视频", _spec("clips"))
    assert result.status == "waiting_approval", result.message
    assert "待审核" in result.message
    for name in ("角色1", "角色2", "客厅"):
        assert name in result.message


def test_chat_review_flow(env, monkeypatch):  # noqa: F811
    """全程只通过对话完成审核（「都通过」「第 2 镜重画」）。"""
    # 意图桩默认把「分镜图」判成 asset.generate（目标是资产）；这里改判 shot.generate，
    # 让目标阶段是分镜图，才能覆盖「资产审核 → 分镜图生成 → 分镜图审核」两段式对话审核。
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

    # 1. 目标分镜图 → 资产审核
    _chat(client, session_id, "做完这个项目的分镜图")
    payload = _last_assistant(factory, session_id)["payload"]
    assert payload.get("lifecycle_state") == "waiting_approval", payload
    assert (payload.get("review") or {}).get("stage") == "assets", payload

    # 2. 对话通过全部资产
    _chat(client, session_id, "都通过")
    payload = _last_assistant(factory, session_id)["payload"]
    assert len(payload.get("review_applied") or []) >= 3, payload

    # 3. 分镜图生成需要审批（审核仍全部在对话里完成）
    _drive(factory, project_id)

    # 4. 继续 → 分镜图审核
    _chat(client, session_id, "继续上次的任务")
    payload = _last_assistant(factory, session_id)["payload"]
    review = payload.get("review") or {}
    assert payload.get("lifecycle_state") == "waiting_approval", payload
    assert review.get("stage") == "keyframes", payload
    assert len(review["targets"]) == 2

    # 5. 第 2 镜重画
    _chat(client, session_id, "第 2 镜重画")
    payload = _last_assistant(factory, session_id)["payload"]
    applied = payload.get("review_applied") or []
    assert len(applied) == 1, payload
    assert applied[0]["action"] != "approve"

    # 6. 重新生成分镜图（审批 + 执行）
    _drive(factory, project_id)
    _g6 = _goals(factory, session_id)[-1]

    # 7. 继续 → 再次审核（第 2 镜重绘完成，两镜都待审）
    _chat(client, session_id, "继续上次的任务")
    payload = _last_assistant(factory, session_id)["payload"]
    review = payload.get("review") or {}
    assert payload.get("lifecycle_state") == "waiting_approval", payload
    assert review.get("stage") == "keyframes", payload
    assert len(review["targets"]) == 2

    # 8. 都通过 → 目标 keyframes 完成
    _chat(client, session_id, "都通过")
    payload = _last_assistant(factory, session_id)["payload"]
    assert len(payload.get("review_applied") or []) == 2, payload

    goal = _goals(factory, session_id)[-1]
    assert goal["lifecycle"] == "completed", _last_reply(factory, session_id)
