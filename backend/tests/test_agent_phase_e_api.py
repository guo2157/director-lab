"""Agent Runtime Phase E1 接口测试。

使用 env fixture（临时库，不触碰真实业务数据库）。
复用 Phase B _session / _seed_project 创建沙箱内的 Agent 会话与 Goal。
"""
from __future__ import annotations

from datetime import datetime

from sqlalchemy.orm import sessionmaker

from app.models import ids
from app.models.agent import AgentGoal, AgentPlan, AgentPlanStep, AgentSession
from tests.test_agent_phase_b_e2e import env  # noqa: F401


def _seed_session_and_goal(factory: sessionmaker) -> tuple[str, str, str]:
    """在临时库中创建 AgentSession + AgentGoal + AgentPlan + 3 个 AgentPlanStep。

    Returns (session_id, goal_id, plan_id)。
    """
    db = factory()
    try:
        now = datetime.now()
        session_id = ids.agent_session_id()
        db.add(AgentSession(
            id=session_id, title="E1 测试会话", status="active",
            created_at=now, updated_at=now,
        ))
        db.flush()

        goal_id = ids.agent_goal_id()
        db.add(AgentGoal(
            id=goal_id, session_id=session_id, project_id=None,
            description="E1 测试目标", goal_type="user_request",
            status="active", lifecycle_state="running",
            constraints={
                "goal_spec": {"target_stage": "keyframes", "scope": {}},
            },
            success_criteria=[],
            created_at=now, updated_at=now,
        ))
        db.flush()

        plan_id = ids.agent_plan_id()
        db.add(AgentPlan(
            id=plan_id, goal_id=goal_id, revision=1, status="active",
            parent_plan_id=None, plan_json={"reason": "初始计划"},
            created_at=now, updated_at=now,
        ))
        db.flush()

        for i in range(3):
            db.add(AgentPlanStep(
                id=ids.agent_plan_step_id(),
                task_id="",
                plan_id=plan_id,
                step_index=i,
                step_type="tool_call",
                step_key=f"step_{i}",
                tool_name="test_tool",
                description=f"步骤 {i}",
                status="succeeded",
                retry_count=0,
                created_at=now, updated_at=now,
            ))
        db.commit()
        return session_id, goal_id, plan_id
    finally:
        db.close()


def _seed_goal_with_failed_step(factory: sessionmaker) -> tuple[str, list[dict]]:
    """创建 Goal + Plan + 一个 succeeded 步骤 + 一个 failed(tool_internal_error) 步骤。

    Returns (goal_id, steps)。
    """
    db = factory()
    try:
        now = datetime.now()
        session_id = ids.agent_session_id()
        db.add(AgentSession(
            id=session_id, title="E1 失败步骤测试", status="active",
            created_at=now, updated_at=now,
        ))
        db.flush()

        goal_id = ids.agent_goal_id()
        db.add(AgentGoal(
            id=goal_id, session_id=session_id, project_id=None,
            description="E1 失败步骤", goal_type="user_request",
            status="active", lifecycle_state="failed",
            constraints={"goal_spec": {"target_stage": "keyframes", "scope": {}}},
            success_criteria=[],
            created_at=now, updated_at=now,
        ))
        db.flush()

        plan_id = ids.agent_plan_id()
        db.add(AgentPlan(
            id=plan_id, goal_id=goal_id, revision=1, status="active",
            created_at=now, updated_at=now,
        ))
        db.flush()

        # succeeded 步骤
        sid_ok = ids.agent_plan_step_id()
        db.add(AgentPlanStep(
            id=sid_ok, task_id="", plan_id=plan_id, step_index=0,
            step_type="tool_call", step_key="step_ok",
            tool_name="test_tool", status="succeeded", retry_count=0,
            created_at=now, updated_at=now,
        ))
        # failed 步骤（可重试的错误码）
        sid_fail = ids.agent_plan_step_id()
        db.add(AgentPlanStep(
            id=sid_fail, task_id="", plan_id=plan_id, step_index=1,
            step_type="tool_call", step_key="step_fail",
            tool_name="test_tool", status="failed", retry_count=0,
            error_code="tool_internal_error", error_message="工具内部错误",
            created_at=now, updated_at=now,
        ))
        db.commit()

        steps = [
            {"id": sid_ok, "status": "succeeded"},
            {"id": sid_fail, "status": "failed"},
        ]
        return goal_id, steps
    finally:
        db.close()


class TestPlanHistory:
    def test_list_plans_404_for_nonexistent_goal(self, env):
        resp = env["client"].get("/api/agent/goals/nonexistent/plans")
        assert resp.status_code == 404

    def test_list_plans_summary(self, env):
        factory = env["factory"]
        _, goal_id, plan_id = _seed_session_and_goal(factory)
        resp = env["client"].get(f"/api/agent/goals/{goal_id}/plans")
        assert resp.status_code == 200
        body = resp.json()
        assert body["goal_id"] == goal_id
        items = body["items"]
        assert isinstance(items, list)
        assert len(items) >= 1
        first = items[0]
        assert first["plan_id"] == plan_id
        assert first["revision"] == 1
        assert first["status"] == "active"
        assert "reason" in first
        assert isinstance(first["steps_count"], int)
        assert first["steps_count"] >= 1

    def test_get_plan_detail(self, env):
        factory = env["factory"]
        _, goal_id, plan_id = _seed_session_and_goal(factory)
        resp = env["client"].get(f"/api/agent/goals/{goal_id}/plans/{plan_id}")
        assert resp.status_code == 200
        body = resp.json()
        assert body["plan_id"] == plan_id
        assert body["revision"] == 1
        assert isinstance(body["steps"], list)
        for step in body["steps"]:
            assert "step_type" in step
            assert "retry_count" in step

    def test_plan_detail_404_for_wrong_goal(self, env):
        factory = env["factory"]
        _, _, plan_id = _seed_session_and_goal(factory)
        resp = env["client"].get(f"/api/agent/goals/nonexistent/plans/{plan_id}")
        assert resp.status_code == 404


class TestStageProgress:
    def test_goal_status_includes_stage_progress(self, env):
        factory = env["factory"]
        _, goal_id, _ = _seed_session_and_goal(factory)
        resp = env["client"].get(f"/api/agent/goals/{goal_id}")
        assert resp.status_code == 200
        body = resp.json()
        sp = body.get("stage_progress")
        # 无 project_id 时可能为 None
        if sp is not None:
            assert isinstance(sp, list)


class TestWaitingSummary:
    def test_goal_status_includes_waiting(self, env):
        factory = env["factory"]
        _, goal_id, _ = _seed_session_and_goal(factory)
        resp = env["client"].get(f"/api/agent/goals/{goal_id}")
        assert resp.status_code == 200
        body = resp.json()
        waiting = body.get("waiting")
        assert isinstance(waiting, dict)
        for key in ("approvals", "jobs", "user", "reviews"):
            assert key in waiting
            assert isinstance(waiting[key], list)


class TestRetryStep:
    def test_retry_not_allowed_for_succeeded(self, env):
        factory = env["factory"]
        goal_id, steps = _seed_goal_with_failed_step(factory)
        ok_step = next(s for s in steps if s["status"] == "succeeded")
        resp = env["client"].post(
            f"/api/agent/goals/{goal_id}/steps/{ok_step['id']}/retry")
        assert resp.status_code == 409
        assert "not_retryable" in resp.json()["detail"]["code"]

    def test_retry_failed_allowed(self, env):
        factory = env["factory"]
        goal_id, steps = _seed_goal_with_failed_step(factory)
        fail_step = next(s for s in steps if s["status"] == "failed")
        resp = env["client"].post(
            f"/api/agent/goals/{goal_id}/steps/{fail_step['id']}/retry")
        assert resp.status_code == 200
        # 重试后步骤应设置为 pending
        body = resp.json()
        updated = next(
            (s for s in body.get("steps", []) if s["id"] == fail_step["id"]), None)
        if updated is not None:
            assert updated["status"] == "pending"

    def test_retry_404_for_nonexistent_step(self, env):
        factory = env["factory"]
        _, goal_id, _ = _seed_session_and_goal(factory)
        resp = env["client"].post(
            f"/api/agent/goals/{goal_id}/steps/nonexistent/retry")
        assert resp.status_code == 404


class TestAdjustGoalSpec:
    def test_spec_no_change(self, env):
        factory = env["factory"]
        _, goal_id, _ = _seed_session_and_goal(factory)
        resp = env["client"].post(
            f"/api/agent/goals/{goal_id}/spec",
            json={"target_stage": "keyframes"},
        )
        assert resp.status_code == 200
        assert resp.json()["goal_id"] == goal_id

    def test_spec_404_for_nonexistent_goal(self, env):
        resp = env["client"].post(
            "/api/agent/goals/nonexistent/spec",
            json={"target_stage": "assets"},
        )
        assert resp.status_code == 404

def _seed_project_goal(
    factory: sessionmaker, project_id: str, *, lifecycle_state: str = "running"
) -> tuple[str, str]:
    """为指定项目创建 AgentSession + AgentGoal（带 project_id）。
    Returns (goal_id, session_id)。
    """
    db = factory()
    try:
        now = datetime.now()
        session_id = ids.agent_session_id()
        db.add(AgentSession(
            id=session_id, title="E7 横幅会话", status="active",
            created_at=now, updated_at=now,
        ))
        db.flush()
        goal_id = ids.agent_goal_id()
        db.add(AgentGoal(
            id=goal_id, session_id=session_id, project_id=project_id,
            description="项目横幅目标", goal_type="user_request",
            status="active", lifecycle_state=lifecycle_state,
            constraints={"goal_spec": {"target_stage": "assets", "scope": {}}},
            success_criteria=[], created_at=now, updated_at=now,
        ))
        db.commit()
        return goal_id, session_id
    finally:
        db.close()


class TestProjectGoalBanner:
    def test_project_goal_null_for_unknown_project(self, env):
        resp = env["client"].get("/api/agent/projects/nonexistent/goal")
        assert resp.status_code == 200
        assert resp.json() == {"goal": None}

    def test_project_goal_returns_active_summary(self, env):
        from tests.test_agent_phase_b_e2e import _seed_project
        factory = env["factory"]
        project_id = _seed_project(factory)
        goal_id, session_id = _seed_project_goal(factory, project_id)
        resp = env["client"].get(f"/api/agent/projects/{project_id}/goal")
        assert resp.status_code == 200
        goal = resp.json()["goal"]
        assert goal is not None
        assert goal["goal_id"] == goal_id
        assert goal["session_id"] == session_id
        assert goal["description"] == "项目横幅目标"
        assert goal["lifecycle_state"] == "running"
        assert isinstance(goal["waiting_count"], int)
        assert isinstance(goal["headline"], str)

    def test_project_goal_skips_finished_goal(self, env):
        from tests.test_agent_phase_b_e2e import _seed_project
        factory = env["factory"]
        project_id = _seed_project(factory)
        _seed_project_goal(factory, project_id, lifecycle_state="completed")
        resp = env["client"].get(f"/api/agent/projects/{project_id}/goal")
        assert resp.status_code == 200
        assert resp.json() == {"goal": None}
