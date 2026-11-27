"""C5 验收测试：通用的审批支撑步骤。

覆盖：
- 审批在页面执行后回写 Runtime 步骤（同步 / 失败），避免恢复时重复执行
- Runtime 恢复阶段识别「已由页面执行」的审批
- 审批执行成功后关闭承载它的 AgentTask
"""
from __future__ import annotations

import pytest

from app.models import AgentConfirmation, AgentGoal, AgentTask, ids
from app.services import planner
from app.services.approvals import create_confirmation, resolve_confirmation
from app.services.execution_manager import apply_confirmation_execution


def _plan_with_step(
    db,
    *,
    goal_id: str,
    session_id: str,
    tool_name: str,
    args: dict,
    confirmation_id: str | None = None,
    status: str = "waiting_approval",
):
    plan = planner.Plan(
        plan_id=planner.agent_plan_id(),
        goal_id=goal_id,
        revision=1,
        metadata={"description": "审批支撑测试", "project_id": args.get("project_id")},
    )
    plan.steps.append(
        planner.PlanStep(
            step_key=f"{tool_name}:1",
            tool_name=tool_name,
            description="审批步骤",
            args=args,
            estimated_timeout=60,
        )
    )
    planner.save_plan(db, plan)
    planner.save_plan_steps(db, plan)
    db.commit()

    from app.models.agent import AgentPlanStep

    step = (
        db.query(AgentPlanStep)
        .filter(AgentPlanStep.plan_id == plan.plan_id)
        .one()
    )
    step.requires_approval = True
    step.confirmation_id = confirmation_id
    step.status = status
    db.commit()
    return plan, step


def _goal(db, session_id: str):
    row = AgentGoal(
        id=ids.agent_goal_id(),
        session_id=session_id,
        description="完成合成",
        goal_type="user_request",
        constraints={},
        status="active",
    )
    db.add(row)
    db.commit()
    return row


def _approved_confirmation(db, session_id: str, tool_name: str, args: dict):
    confirmation = create_confirmation(
        db, session_id=session_id, tool_name=tool_name, args=args
    )
    resolve_confirmation(db, confirmation_id=confirmation.id, approve=True)
    db.refresh(confirmation)
    return confirmation


def test_apply_execution_marks_step_succeeded(db):
    session_id = ids.agent_session_id()
    goal = _goal(db, session_id)
    confirmation = _approved_confirmation(
        db, session_id, "compose_video", {"project_id": "proj_c5"}
    )
    _plan, step = _plan_with_step(
        db,
        goal_id=goal.id,
        session_id=session_id,
        tool_name="compose_video",
        args={"project_id": "proj_c5"},
        confirmation_id=confirmation.id,
    )

    count = apply_confirmation_execution(
        db,
        confirmation_id=confirmation.id,
        data={"compose_id": "cmp_1"},
        session_id=session_id,
    )
    db.commit()
    db.refresh(step)

    assert count == 1
    assert step.status == "succeeded"
    assert step.result["executed_confirmation_id"] == confirmation.id
    # 已消费：恢复阶段不会再把它当成「获批待执行」
    from app.services.execution_manager import _step_is_approved

    approved, consumed_id = _step_is_approved(db, step)
    assert approved is False
    assert consumed_id is None
    # 重复执行同一审批不会再次改动步骤
    assert (
        apply_confirmation_execution(
            db, confirmation_id=confirmation.id, data={"compose_id": "cmp_1"}
        )
        == 0
    )


def test_plan_step_with_approval_tool_creates_confirmation(db):
    """目录声明需审批的工具进入计划后，执行时自动申请审批并停在 waiting_approval。"""
    session_id = ids.agent_session_id()
    goal = _goal(db, session_id)
    plan, step = _plan_with_step(
        db,
        goal_id=goal.id,
        session_id=session_id,
        tool_name="compose_video",
        args={"project_id": "proj_c5"},
        status="pending",
    )

    from app.services.execution_manager import execute_step

    outcome = execute_step(
        db,
        step_id=step.id,
        plan_id=plan.plan_id,
        goal_id=goal.id,
        session_id=session_id,
        project_id="proj_c5",
    )
    db.commit()
    db.refresh(step)

    assert outcome["step_status"] == "waiting_approval"
    assert step.status == "waiting_approval"
    assert step.confirmation_id
    confirmation = db.get(AgentConfirmation, step.confirmation_id)
    assert confirmation.tool_name == "compose_video"
    assert confirmation.status == "pending"
    # 未获批前不产生任何副作用
    assert step.result is None or not step.result


def test_apply_execution_failure_marks_step_failed(db):
    session_id = ids.agent_session_id()
    goal = _goal(db, session_id)
    confirmation = _approved_confirmation(
        db, session_id, "export_video", {"project_id": "proj_c5"}
    )
    _plan, step = _plan_with_step(
        db,
        goal_id=goal.id,
        session_id=session_id,
        tool_name="export_video",
        args={"project_id": "proj_c5"},
        confirmation_id=confirmation.id,
    )

    apply_confirmation_execution(
        db,
        confirmation_id=confirmation.id,
        ok=False,
        error_code="tool_internal_error",
        error_message="导出失败",
        session_id=session_id,
    )
    db.commit()
    db.refresh(step)

    assert step.status == "failed"
    assert step.error_code == "tool_internal_error"
    assert step.result["executed_confirmation_id"] == confirmation.id


def test_resume_skips_confirmation_executed_outside(db, monkeypatch):
    session_id = ids.agent_session_id()
    goal = _goal(db, session_id)
    confirmation = _approved_confirmation(
        db, session_id, "compose_video", {"project_id": "proj_c5"}
    )
    _plan, step = _plan_with_step(
        db,
        goal_id=goal.id,
        session_id=session_id,
        tool_name="compose_video",
        args={"project_id": "proj_c5"},
        confirmation_id=confirmation.id,
    )
    # 模拟页面已执行但状态还没同步（例如旧数据）
    step.result = {"ok": True, "executed_confirmation_id": confirmation.id}
    db.commit()

    from app.services import agent_runtime as runtime_mod

    def _boom(*args, **kwargs):
        raise AssertionError("已执行的审批不应再次调用工具")

    monkeypatch.setattr(runtime_mod, "invoke_tool", _boom, raising=False)

    runtime_mod._resume_step_after_approval(db, step)
    db.commit()
    db.refresh(step)

    assert step.status == "succeeded"
    assert step.completed_at is not None


@pytest.fixture()
def client(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient

    from app.core.database import make_engine
    from app.main import app
    from app.models import Base

    db_file = tmp_path / "c5.db"
    engine = make_engine(f"sqlite:///{db_file}")
    Base.metadata.create_all(engine)
    import app.core.database as db_mod

    monkeypatch.setattr(db_mod, "engine", engine)
    from sqlalchemy.orm import sessionmaker

    monkeypatch.setattr(
        db_mod,
        "SessionLocal",
        sessionmaker(bind=engine, autoflush=False, expire_on_commit=False),
    )
    return TestClient(app)


def test_execute_approval_writes_back_runtime_step(client, monkeypatch):
    """页面点击执行 → 绑定该审批的 Runtime 步骤收敛为 succeeded，任务关闭。"""
    import app.core.database as db_mod
    from app.services.agent_tool_impls import ToolResult

    session_id = client.post("/api/agent/sessions", json={"title": "C5"}).json()["id"]
    db = db_mod.SessionLocal()
    try:
        goal = _goal(db, session_id)
        args = {"project_id": "proj_c5", "aspect_ratio": "9:16"}
        confirmation = _approved_confirmation(db, session_id, "compose_video", args)
        _plan, step = _plan_with_step(
            db,
            goal_id=goal.id,
            session_id=session_id,
            tool_name="compose_video",
            args=args,
            confirmation_id=confirmation.id,
        )
        confirmation_id = confirmation.id
        step_id = step.id
        task_id = confirmation.task_id
    finally:
        db.close()

    from app.services import pipeline_tools

    def _fake_execute(db_, tool_name, *, approved=False, **kwargs):
        assert approved is True
        return ToolResult(ok=True, data={"compose_id": "cmp_c5"})

    monkeypatch.setattr(pipeline_tools, "execute_pipeline_tool", _fake_execute)

    resp = client.post(
        f"/api/agent/sessions/{session_id}/approvals/{confirmation_id}/execute",
        json={},
    )
    assert resp.status_code == 200, resp.text

    db = db_mod.SessionLocal()
    try:
        from app.models.agent import AgentPlanStep

        step = db.get(AgentPlanStep, step_id)
        assert step.status == "succeeded"
        assert step.result["executed_confirmation_id"] == confirmation_id
        task = db.get(AgentTask, task_id)
        assert task.status == "completed"
        conf = db.get(AgentConfirmation, confirmation_id)
        assert conf.status == "approved"
    finally:
        db.close()


def test_non_approval_step_untouched(db):
    """没有绑定审批的步骤不受审批执行回写影响。"""
    session_id = ids.agent_session_id()
    goal = _goal(db, session_id)
    _plan, step = _plan_with_step(
        db,
        goal_id=goal.id,
        session_id=session_id,
        tool_name="save_script",
        args={"project_id": "proj_c5"},
        status="pending",
    )
    assert (
        apply_confirmation_execution(
            db, confirmation_id="conf_none", data={"ok": 1}, session_id=session_id
        )
        == 0
    )
    db.refresh(step)
    assert step.status == "pending"
