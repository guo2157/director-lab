"""C7 验收测试：目标级预算。

覆盖：
- 创建 Job 的步骤执行前检查 Job 预算，超限停在 waiting_user
- track_job 步骤不计入任务数
- 提高上限后解除等待态并可继续
- 不允许把上限降到当前用量以下
- 账本跨会话持久化
- 墙钟超限判定
"""
from __future__ import annotations

from datetime import datetime, timedelta

from app.models import AgentGoal, ids
from app.services import planner
from app.services.agent_runtime import tick
from app.services.goal_budget import (
    BUDGET_ERROR_CODE,
    check_budget,
    get_usage,
    record_job_created,
    record_llm_call,
    record_step_executed,
    set_limits,
)


def _goal(db, *, limits: dict | None = None, usage: dict | None = None):
    constraints: dict = {}
    if limits:
        constraints["budget_limits"] = limits
    if usage:
        constraints["budget_usage"] = usage
    row = AgentGoal(
        id=ids.agent_goal_id(),
        session_id=ids.agent_session_id(),
        description="推进到成片",
        goal_type="user_request",
        constraints=constraints,
        status="active",
    )
    db.add(row)
    db.commit()
    return row


def _plan_with_step(
    db,
    *,
    goal_id: str,
    tool_name: str,
    args: dict,
    status: str = "pending",
    step_type: str = "tool_call",
    job_id: str | None = None,
):
    plan = planner.Plan(
        plan_id=planner.agent_plan_id(),
        goal_id=goal_id,
        revision=1,
        metadata={"description": "预算测试", "project_id": args.get("project_id")},
    )
    plan.steps.append(
        planner.PlanStep(
            step_key=f"{tool_name}:1",
            tool_name=tool_name,
            description="预算步骤",
            args=args,
            estimated_timeout=60,
        )
    )
    planner.save_plan(db, plan)
    planner.save_plan_steps(db, plan)
    db.commit()

    from app.models.agent import AgentPlanStep

    step = db.query(AgentPlanStep).filter(AgentPlanStep.plan_id == plan.plan_id).one()
    step.status = status
    step.step_type = step_type
    step.job_id = job_id
    db.commit()
    return plan, step


def test_job_budget_blocks_before_creation(db):
    goal = _goal(db, limits={"max_jobs": 1}, usage={"jobs_created": 1, "job_ids": ["job_1"]})
    _plan, step = _plan_with_step(
        db, goal_id=goal.id, tool_name="run_generate", args={"project_id": "proj_c7"}
    )

    result = tick(None, goal.id, trigger="manual", db=db)
    db.refresh(step)
    db.refresh(goal)

    assert result.status == "waiting_user"
    assert any(e.get("error_code") == BUDGET_ERROR_CODE for e in result.errors)
    assert "上限提高到" in result.message
    assert step.status == "waiting_user"
    assert step.error_code == BUDGET_ERROR_CODE
    assert goal.lifecycle_state == "waiting_user"
    assert get_usage(goal)["last_violation"]["kind"] == "jobs"
    # 没有真正执行：失败步骤数保持 0
    assert result.failed_steps == 0


def test_track_job_not_counted(db):
    goal = _goal(db)
    _plan_with_step(
        db,
        goal_id=goal.id,
        tool_name="",
        args={},
        status="waiting_job",
        step_type="track_job",
        job_id="job_track_1",
    )

    tick(None, goal.id, trigger="manual", db=db)

    assert get_usage(goal)["jobs_created"] == 0


def test_raise_budget_releases_blocked_step(db):
    goal = _goal(db, limits={"max_jobs": 1}, usage={"jobs_created": 1})
    _plan, step = _plan_with_step(
        db, goal_id=goal.id, tool_name="run_generate", args={"project_id": "proj_c7"}
    )
    tick(None, goal.id, trigger="manual", db=db)
    db.refresh(step)
    assert step.status == "waiting_user"

    payload, error = set_limits(db, goal.id, max_jobs=3)
    db.commit()
    db.refresh(step)
    db.refresh(goal)

    assert error is None
    assert payload["limits"]["max_jobs"] == 3
    assert payload["released_steps"] == 1
    assert step.status == "pending"
    assert step.error_code is None
    assert goal.lifecycle_state is None
    assert check_budget(db, goal.id, upcoming_jobs=1) is None


def test_cannot_lower_below_usage(db):
    goal = _goal(db, usage={"jobs_created": 3, "job_ids": ["j1", "j2", "j3"]})

    payload, error = set_limits(db, goal.id, max_jobs=2)
    assert payload is None
    assert error == "cannot_lower_below_usage"

    payload, error = set_limits(db, goal.id, max_jobs=5)
    assert error is None
    assert payload["limits"]["max_jobs"] == 5


def test_budget_usage_persisted_across_restart(db, rt_engine):
    from sqlalchemy.orm import sessionmaker

    goal = _goal(db)
    record_job_created(db, goal.id, "job_a")
    record_job_created(db, goal.id, "job_a")  # 去重
    record_job_created(db, goal.id, "job_b")
    record_step_executed(db, goal.id)
    record_llm_call(db, goal.id, tokens=120)
    db.commit()

    other = sessionmaker(bind=rt_engine, autoflush=False, expire_on_commit=False)()
    try:
        fresh = other.get(AgentGoal, goal.id)
        usage = get_usage(fresh)
        assert usage["jobs_created"] == 2
        assert usage["steps_executed"] == 1
        assert usage["llm_calls"] == 1
        assert usage["tokens"] == 120
        assert usage["job_ids"] == ["job_a", "job_b"]
        assert usage["started_at"]
    finally:
        other.close()


def test_wall_clock_exceeded(db):
    goal = _goal(db)
    _payload, error = set_limits(db, goal.id, max_wall_seconds=3600)
    assert error is None
    # 回填一个 3 小时前的开始时间，模拟长跑目标
    constraints = dict(goal.constraints or {})
    usage = get_usage(goal)
    usage["started_at"] = (datetime.now() - timedelta(hours=3)).isoformat()
    constraints["budget_usage"] = usage
    goal.constraints = constraints
    db.commit()

    violation = check_budget(db, goal.id, upcoming_steps=0)
    assert violation is not None
    assert violation.kind == "wall_seconds"
    assert "小时" in violation.message()


def test_step_may_create_job_predicate():
    from app.services.agent_runtime import _step_may_create_job

    assert _step_may_create_job("run_generate") is True
    assert _step_may_create_job("compose_video") is True
    assert _step_may_create_job("get_job") is False
    assert _step_may_create_job("") is False
