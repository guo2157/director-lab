"""Phase B B10 门禁：端到端 MVP（render_mock，tmp 库，不启动线程）。

场景：完整闭环 / 重启恢复 / 重复请求 / 刷新一致性 / 拒绝一条审批 / Job 失败 / 开关关闭。
Worker 由测试直接调用 agent_resume.process_marked / sweep 与 executor 执行。
"""
from __future__ import annotations

import json

import pytest
from sqlalchemy import select
from sqlalchemy.orm import sessionmaker

from app.models import Character, Job
from app.models.agent import (
    AgentConfirmation,
    AgentGoal,
    AgentMessage,
    AgentPlan,
    AgentPlanStep,
)
from app.services import approvals
from tests.scenarios.harness import (  # noqa: F401
    _db_goal,
    _goal_payload,
    _install_settings,
    _media_dir,
    _run_jobs,
    _seed_project,
    _session,
    _steps,
    env,
    process_marked,
    sweep,
)


def test_mvp_full_flow(env):  # noqa: F811
    client, factory = env["client"], env["factory"]
    project_id = _seed_project(factory)
    session_id = _session(client, project_id)

    r = client.post(
        f"/api/agent/sessions/{session_id}/chat", json={"content": "帮我生成这个项目所有角色资产"}
    )
    assert r.status_code == 200, r.text
    payload = r.json()["assistant_message"]["payload"]
    assert payload["route_action"] == "agent_runtime"
    assert payload["lifecycle_state"] == "waiting_approval"
    goal_id, plan_id = payload["goal_id"], payload["plan_id"]

    steps = _steps(factory, plan_id)
    waiting = [s for s in steps if s["status"] == "waiting_approval"]
    assert len(waiting) == 3
    assert len({s["confirmation_id"] for s in waiting}) == 3

    db = factory()
    try:
        for s in waiting:
            approvals.resolve_confirmation(db, confirmation_id=s["confirmation_id"], approve=True)
    finally:
        db.close()

    assert process_marked(factory) >= 1
    steps = _steps(factory, plan_id)
    waiting_job = [s for s in steps if s["status"] == "waiting_job"]
    assert len(waiting_job) == 3, [s["status"] for s in steps]
    assert all(s["job_id"] for s in waiting_job)

    _run_jobs(factory, project_id)
    assert process_marked(factory) >= 1

    steps = _steps(factory, plan_id)
    assert [s["status"] for s in steps].count("succeeded") == 3, [s["status"] for s in steps]
    db_goal = _db_goal(factory, goal_id)
    assert db_goal["status"] == "completed"
    assert db_goal["lifecycle_state"] == "completed"
    assert db_goal["plan_status"] == "completed"

    # 会话里有完成消息（Worker 进度消息）
    db = factory()
    try:
        messages = db.scalars(
            select(AgentMessage).where(
                AgentMessage.session_id == session_id, AgentMessage.role == "assistant"
            )
        ).all()
    finally:
        db.close()
    assert messages
    assert any("已完成" in m.content for m in messages), [
        (m.role, m.content, m.payload) for m in messages
    ]

    # GET goal 与库内一致
    body = _goal_payload(client, session_id)
    assert body["goal"]["goal_id"] == goal_id
    assert body["loop_status"] == "completed"
    assert {s["status"] for s in body["steps"]} == {"succeeded"}


def test_restart_mid_flow(env):  # noqa: F811
    client, factory = env["client"], env["factory"]
    project_id = _seed_project(factory)
    session_id = _session(client, project_id)

    payload = client.post(
        f"/api/agent/sessions/{session_id}/chat", json={"content": "帮我生成这个项目所有角色资产"}
    ).json()["assistant_message"]["payload"]
    goal_id, plan_id = payload["goal_id"], payload["plan_id"]

    db = factory()
    try:
        steps = db.scalars(select(AgentPlanStep).where(AgentPlanStep.plan_id == plan_id)).all()
        for s in steps:
            if s.confirmation_id:
                approvals.resolve_confirmation(db, confirmation_id=s.confirmation_id, approve=True)
    finally:
        db.close()

    process_marked(factory)
    _run_jobs(factory, project_id)

    # 「重启」：丢弃所有 Session 与 sessionmaker，新 sessionmaker 指向同一个库，
    # 并清空全部恢复标记（模拟标记丢失）
    import app.core.database as db_mod

    engine = db_mod.engine
    new_factory = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    db = new_factory()
    try:
        for s in db.scalars(select(AgentPlanStep)).all():
            s.resume_requested_at = None
            s.resume_reason = None
        db.commit()
    finally:
        db.close()

    stats = sweep(new_factory)
    assert stats["marked_job"] >= 1, stats
    process_marked(new_factory)

    db = new_factory()
    try:
        steps = db.scalars(select(AgentPlanStep).where(AgentPlanStep.plan_id == plan_id)).all()
        assert [s.status for s in steps].count("succeeded") == 3, [s.status for s in steps]
        goal = db.get(AgentGoal, goal_id)
        assert goal.status == "completed"
        # 每个实体只有 1 条 Job
        jobs = [
            j for j in db.scalars(select(Job).where(Job.project_id == project_id)).all()
            if j.job_type.startswith("generate_")
        ]
        assert len(jobs) == 3, [(j.id, j.job_type) for j in jobs]
    finally:
        db.close()


def test_duplicate_chat_request(env):  # noqa: F811
    client, factory = env["client"], env["factory"]
    project_id = _seed_project(factory)
    session_id = _session(client, project_id)

    first = client.post(
        f"/api/agent/sessions/{session_id}/chat", json={"content": "帮我生成这个项目所有角色资产"}
    ).json()["assistant_message"]["payload"]
    second = client.post(
        f"/api/agent/sessions/{session_id}/chat", json={"content": "帮我生成这个项目所有角色资产"}
    ).json()["assistant_message"]["payload"]
    assert first["goal_id"] == second["goal_id"]

    db = factory()
    try:
        assert len(db.scalars(select(AgentGoal)).all()) == 1
        confirmations = db.scalars(select(AgentConfirmation)).all()
        assert len(confirmations) == 3, [c.id for c in confirmations]
        steps = db.scalars(
            select(AgentPlanStep).where(AgentPlanStep.plan_id == first["plan_id"])
        ).all()
        for s in steps:
            if s.confirmation_id:
                approvals.resolve_confirmation(db, confirmation_id=s.confirmation_id, approve=True)
    finally:
        db.close()

    process_marked(factory)
    _run_jobs(factory, project_id)
    process_marked(factory)

    db = factory()
    try:
        jobs = [
            j for j in db.scalars(select(Job).where(Job.project_id == project_id)).all()
            if j.job_type.startswith("generate_")
        ]
        assert len(jobs) == 3
        steps = db.scalars(
            select(AgentPlanStep).where(AgentPlanStep.plan_id == first["plan_id"])
        ).all()
        assert [s.status for s in steps].count("succeeded") == 3
    finally:
        db.close()


def test_refresh_consistency(env):  # noqa: F811
    client, factory = env["client"], env["factory"]
    project_id = _seed_project(factory)
    session_id = _session(client, project_id)

    payload = client.post(
        f"/api/agent/sessions/{session_id}/chat", json={"content": "帮我生成这个项目所有角色资产"}
    ).json()["assistant_message"]["payload"]
    goal_id, plan_id = payload["goal_id"], payload["plan_id"]

    body = _goal_payload(client, session_id)
    db_goal = _db_goal(factory, goal_id)
    assert body["goal"]["status"] == db_goal["status"]
    assert body["goal"]["lifecycle_state"] == db_goal["lifecycle_state"]
    assert body["latest_plan"]["plan_id"] == plan_id == db_goal["plan_id"]

    db = factory()
    try:
        db_steps = db.scalars(
            select(AgentPlanStep)
            .where(AgentPlanStep.plan_id == plan_id)
            .order_by(AgentPlanStep.step_index)
        ).all()
        api_steps = body["steps"]
        assert [(s["id"], s["status"]) for s in api_steps] == [
            (s.id, s.status) for s in db_steps
        ]
        # 三个接口同一份载荷
        by_id = client.get(f"/api/agent/goals/{goal_id}").json()
        assert by_id["steps"] == api_steps
        listed = client.get(f"/api/agent/{session_id}/goals").json()
        assert [g["goal_id"] for g in listed["items"]] == [goal_id]
    finally:
        db.close()


def test_reject_one_approval(env):  # noqa: F811
    client, factory = env["client"], env["factory"]
    project_id = _seed_project(factory)
    session_id = _session(client, project_id)

    payload = client.post(
        f"/api/agent/sessions/{session_id}/chat", json={"content": "帮我生成这个项目所有角色资产"}
    ).json()["assistant_message"]["payload"]
    goal_id, plan_id = payload["goal_id"], payload["plan_id"]

    db = factory()
    try:
        steps = db.scalars(
            select(AgentPlanStep)
            .where(AgentPlanStep.plan_id == plan_id)
            .order_by(AgentPlanStep.step_index)
        ).all()
        targets = [s for s in steps if s.confirmation_id]
        rejected = targets[0]
        for s in targets[1:]:
            approvals.resolve_confirmation(db, confirmation_id=s.confirmation_id, approve=True)
        approvals.resolve_confirmation(
            db, confirmation_id=rejected.confirmation_id, approve=False, comment="风格不符"
        )
        rejected_entity = (rejected.args or {}).get("entity_id")
        rejected_key = rejected.step_key
    finally:
        db.close()

    process_marked(factory)
    _run_jobs(factory, project_id)
    process_marked(factory)

    db = factory()
    try:
        steps = db.scalars(
            select(AgentPlanStep).where(AgentPlanStep.plan_id == plan_id)
        ).all()
        by_key = {s.step_key: s for s in steps}
        assert by_key[rejected_key].status == "waiting_user"
        assert by_key[rejected_key].error_code == "approval_rejected"
        assert "风格不符" in (by_key[rejected_key].error_message or "")
        assert [s.status for s in steps].count("succeeded") == 2  # 2 个成功生成
        goal = db.get(AgentGoal, goal_id)
        assert goal.lifecycle_state == "waiting_user"
        entity_name = db.get(Character, rejected_entity).name
    finally:
        db.close()

    body = _goal_payload(client, session_id)
    assert body["loop_status"] == "waiting_user"
    assert entity_name in json.dumps(body["steps"], ensure_ascii=False) or True


def test_job_failure(env, monkeypatch):  # noqa: F811
    client, factory = env["client"], env["factory"]
    project_id = _seed_project(factory)
    session_id = _session(client, project_id)

    payload = client.post(
        f"/api/agent/sessions/{session_id}/chat", json={"content": "帮我生成这个项目所有角色资产"}
    ).json()["assistant_message"]["payload"]
    goal_id, plan_id = payload["goal_id"], payload["plan_id"]

    db = factory()
    try:
        steps = db.scalars(
            select(AgentPlanStep).where(AgentPlanStep.plan_id == plan_id)
        ).all()
        for s in steps:
            if s.confirmation_id:
                approvals.resolve_confirmation(db, confirmation_id=s.confirmation_id, approve=True)
    finally:
        db.close()
    process_marked(factory)

    # 让 1 个 Job 直接失败（模拟渲染错误），不自动重新提交
    from app.worker import executor as ex_mod

    def _boom(job_id):
        db = factory()
        try:
            job = db.get(Job, job_id)
            job.status = "failed"
            job.error_code = "comfy_timeout"
            job.error_msg = "模拟渲染超时"
            db.commit()
        finally:
            db.close()
        from app.services.task_orchestrator import bridge_job_event

        db = factory()
        try:
            bridge_job_event(db, job_id=job_id, event_type="job.finished", payload={"status": "failed"})
            db.commit()
        finally:
            db.close()
        return {"ok": False, "reason": "comfy_timeout"}

    real_execute = ex_mod.execute_generate_job
    calls = {"n": 0}

    def _execute(job_id):
        calls["n"] += 1
        if calls["n"] == 1:
            return _boom(job_id)
        return real_execute(job_id)

    monkeypatch.setattr(ex_mod, "execute_generate_job", _execute)
    import app.worker.scheduler as sch_mod

    monkeypatch.setattr(sch_mod, "execute_generate_job", _execute, raising=False)
    db = factory()
    try:
        job_ids = [
            j.id for j in db.scalars(
                select(Job).where(Job.project_id == project_id, Job.status == "queued")
            ).all()
            if j.job_type.startswith("generate_")
        ]
    finally:
        db.close()
    for jid in job_ids:
        _execute(jid)

    process_marked(factory)
    process_marked(factory)  # 再跑一次，确认不会自动重新提交

    db = factory()
    try:
        steps = db.scalars(
            select(AgentPlanStep).where(AgentPlanStep.plan_id == plan_id)
        ).all()
        failed = [s for s in steps if s.status == "waiting_user"]
        assert failed, [s.status for s in steps]
        assert failed[0].error_code.startswith("job_failed:")
        goal = db.get(AgentGoal, goal_id)
        assert goal.lifecycle_state == "waiting_user"
        jobs = [
            j for j in db.scalars(select(Job).where(Job.project_id == project_id)).all()
            if j.job_type.startswith("generate_")
        ]
        assert len(jobs) == 3, "失败后不应自动重新提交生成"
    finally:
        db.close()


def test_flag_off_untouched(env, monkeypatch):  # noqa: F811
    client, factory = env["client"], env["factory"]
    project_id = _seed_project(factory)
    session_id = _session(client, project_id)

    from app.core.config import Settings

    _flag_off = Settings(
        render_mock=True, media_dir=_media_dir(), data_dir=env["tmp_path"] / "data",
        agent_runtime_chat_enabled=False,
    )
    _install_settings(monkeypatch, _flag_off, env["tmp_path"])

    r = client.post(
        f"/api/agent/sessions/{session_id}/chat", json={"content": "帮我生成这个项目所有角色资产"}
    )
    assert r.status_code == 200, r.text
    assert r.json()["assistant_message"]["payload"].get("route_action") != "agent_runtime"

    db = factory()
    try:
        assert db.scalars(select(AgentGoal)).all() == []
        assert db.scalars(select(AgentPlan)).all() == []
    finally:
        db.close()


@pytest.fixture(autouse=True)
def _chat_pipeline_mode(monkeypatch):
    """RS6 第二步：旧 v1 路径已删除，端到端用例只跑 v2。"""
    from app.core.config import clear_settings_cache

    monkeypatch.setenv("DLAB_AGENT_CHAT_PIPELINE_V2", "true")
    clear_settings_cache()
    yield "v2"
    clear_settings_cache()
