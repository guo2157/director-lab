"""Phase G / P0-1：审批写入与 Runtime 事务边界回归测试。

背景：`approvals.create_confirmation()` 原实现内部直接 `db.commit()`，
而 Agent Runtime 的步骤执行路径（execution_manager.execute_step →
_ensure_step_confirmation）依赖「内部只 flush、入口统一提交」。审批服务提前提交
会把步骤锁（CAS pending→running）也顺带提交，导致步骤中途异常时卡在 running 且
锁不回收。

修复：拆出 `create_confirmation_in_transaction()`（只 add/flush），Runtime 路径改用它；
`create_confirmation()` 保留 commit 语义给 HTTP / Handler 等自持事务的调用方。

覆盖：
1. 事务内版本不 commit（外部回滚 → 无孤立 AgentTask / AgentConfirmation）
2. Runtime 步骤中途异常 → 审批记录与步骤锁一并回滚（无残锁 / 无孤立审批）
3. 同一 Runtime 步骤重复 tick → 不产生重复审批记录（幂等）
4. 同一审批重复裁决 → 第二次 409，不重复写审计消息
5. 入口级 create_confirmation 仍会提交（旧调用路径不被破坏）
"""
from __future__ import annotations

import pytest
from sqlalchemy import select

from app.models import AgentConfirmation, AgentTask, ids
from app.services import approvals
from app.services import planner as planner_mod
from app.services.agent_runtime import run_agent_loop
from app.services.execution_manager import execute_step
from tests.agent_runtime_fixtures import fake_tool, mk_project
from tests.test_agent_runtime_tx import _fixed_plan


@pytest.fixture()
def project(db):
    return mk_project(db, with_script=True, with_parse=True)


def _count_tasks(db, session_id: str) -> int:
    return len(
        db.scalars(select(AgentTask).where(AgentTask.session_id == session_id)).all()
    )


def _count_confirmations(db, session_id: str) -> int:
    return len(
        db.scalars(
            select(AgentConfirmation)
            .join(AgentTask, AgentConfirmation.task_id == AgentTask.id)
            .where(AgentTask.session_id == session_id)
        ).all()
    )


def test_in_transaction_create_rolls_back_on_outer_rollback(db):
    """create_confirmation_in_transaction 不 commit：外层 rollback 后不留任何记录。"""
    sid = ids.agent_session_id()
    assert _count_tasks(db, sid) == 0

    confirmation = approvals.create_confirmation_in_transaction(
        db, session_id=sid, tool_name="request_generate",
        args={"project_id": "p1", "target": "keyframe"},
    )
    # 已 flush（拿到 id），但事务未提交
    assert confirmation.id
    assert _count_tasks(db, sid) == 1

    db.rollback()

    # 回滚后新查询（同 Session 已 rollback，重新读库）→ 无残留
    fresh = db.execute(
        select(AgentTask).where(AgentTask.session_id == sid)
    ).all()
    assert fresh == [], "外层回滚后不应残留 AgentTask"
    assert _count_confirmations(db, sid) == 0, "外层回滚后不应残留 AgentConfirmation"


def test_in_transaction_version_is_idempotent_in_memory(db):
    """同一事务内重复调用相同入参 → 复用同一条（不新增）。"""
    sid = ids.agent_session_id()
    c1 = approvals.create_confirmation_in_transaction(
        db, session_id=sid, tool_name="request_generate", args={"a": 1}
    )
    c2 = approvals.create_confirmation_in_transaction(
        db, session_id=sid, tool_name="request_generate", args={"a": 1}
    )
    assert c1.id == c2.id
    assert _count_tasks(db, sid) == 1
    assert _count_confirmations(db, sid) == 1


def test_runtime_step_exception_rolls_back_confirmation_and_lock(db, project, monkeypatch):
    """Runtime 步骤在执行中抛未捕获异常：审批记录与步骤锁一并回滚，无残锁、无孤立审批。

    受控手法：步骤 C 需要审批，在 _ensure_step_confirmation 之后、返回前注入异常。
    由于 Runtime 入口（_execute_plan_loop → run_agent_loop）会 rollback，
    审批记录（原 create_confirmation 会提前 commit，此前的 bug）不得残留在库中。
    """
    fake_tool(
        monkeypatch, "fake_g_needs_approval",
        returns={"ok": 1}, spec_overrides={"requires_approval": True, "risk_level": "high"},
    )
    _fixed_plan(monkeypatch, "", ["fake_g_needs_approval"])

    from app.services import execution_manager as em

    real_ensure = em._ensure_step_confirmation
    boom = {"fired": False}

    def _ensure_then_boom(*args, **kwargs):
        cid = real_ensure(*args, **kwargs)
        if not boom["fired"]:
            boom["fired"] = True
            raise RuntimeError("inject-after-approval-create")
        return cid

    monkeypatch.setattr(em, "_ensure_step_confirmation", _ensure_then_boom)

    result = run_agent_loop(
        db, session_id="g-tx-rollback", description="审批事务回滚", project_id=project.id
    )
    assert result.status == "failed", (result.status, result.message)
    assert boom["fired"] is True
    db.close()

    # 新连接验证：库中不应残留孤立审批 / AgentTask
    # 复用当前 db 的 engine 新开连接
    from sqlalchemy.orm import sessionmaker

    from app.core.database import SessionLocal  # noqa: F401 - 由 fixture 替换

    engine = db.get_bind()
    Other = sessionmaker(bind=engine)
    other = Other()
    try:
        tasks = other.scalars(
            select(AgentTask).where(AgentTask.session_id == "g-tx-rollback")
        ).all()
        confirmations = other.scalars(
            select(AgentConfirmation)
            .join(AgentTask, AgentConfirmation.task_id == AgentTask.id)
            .where(AgentTask.session_id == "g-tx-rollback")
        ).all()
        assert tasks == [], f"事务回滚后不应残留 AgentTask，实际 {len(tasks)} 条"
        assert confirmations == [], f"事务回滚后不应残留审批，实际 {len(confirmations)} 条"

        from app.models.agent import AgentPlanStep

        steps = other.scalars(
            select(AgentPlanStep).where(AgentPlanStep.plan_id == result.plan_id)
        ).all()
        # 步骤不能卡在 running（步骤锁未提前提交，回滚后应回到初始态）
        assert all(s.status != "running" for s in steps), [
            (s.step_index, s.status, s.lock_owner) for s in steps
        ]
    finally:
        other.close()


def test_repeat_tick_no_duplicate_confirmation(db, project, monkeypatch):
    """同一需要审批的步骤重复执行 → 只产生 1 条审批（幂等）。"""
    fake_tool(
        monkeypatch, "fake_g_repeat",
        returns={"ok": 1}, spec_overrides={"requires_approval": True, "risk_level": "high"},
    )
    goal, plan_mod = _setup_goal_plan(db, monkeypatch, project, "g-repeat", ["fake_g_repeat"])
    from app.models.agent import AgentPlanStep

    step = db.scalars(
        select(AgentPlanStep).where(AgentPlanStep.plan_id == plan_mod.plan_id)
    ).one()

    r1 = execute_step(db, step_id=step.id, plan_id=plan_mod.plan_id,
                      goal_id=goal.goal_id, session_id="g-repeat", project_id=project.id)
    db.commit()
    assert r1["step_status"] == "waiting_approval"
    cid1 = r1["confirmation_id"]
    assert cid1

    # 把步骤放回 pending，再次执行同一工具（模拟重复 tick）
    db.refresh(step)
    step.status = "pending"
    step.lock_owner = None
    step.confirmation_id = None
    db.commit()

    r2 = execute_step(db, step_id=step.id, plan_id=plan_mod.plan_id,
                      goal_id=goal.goal_id, session_id="g-repeat", project_id=project.id)
    db.commit()
    assert r2["step_status"] == "waiting_approval"
    # 幂等：复用同一 pending 审批，不新增
    assert r2["confirmation_id"] == cid1, (r2["confirmation_id"], cid1)
    assert _count_confirmations(db, "g-repeat") == 1


def test_repeat_resolve_rejected_no_duplicate_audit(db):
    """同一审批重复裁决：第二次 409，且不新增审计消息。"""
    from fastapi import HTTPException

    from app.models import AgentMessage

    sid = ids.agent_session_id()
    c = approvals.create_confirmation(
        db, session_id=sid, tool_name="request_generate", args={"x": 1}
    )
    approvals.resolve_confirmation(db, confirmation_id=c.id, approve=True)

    def _audit_count():
        return len(
            db.scalars(
                select(AgentMessage).where(
                    AgentMessage.session_id == sid, AgentMessage.role == "approval"
                )
            ).all()
        )

    after_first = _audit_count()
    assert after_first >= 1

    with pytest.raises(HTTPException) as ei:
        approvals.resolve_confirmation(db, confirmation_id=c.id, approve=True)
    assert ei.value.status_code == 409
    assert _audit_count() == after_first, "重复裁决不得重复写审计消息"


def test_entry_level_create_confirmation_still_commits(db, fresh_session):
    """入口级 create_confirmation 保持提交语义（HTTP / Handler 旧路径不被破坏）。"""
    sid = ids.agent_session_id()
    c = approvals.create_confirmation(
        db, session_id=sid, tool_name="request_generate", args={"y": 2}
    )
    db.close()

    other = fresh_session()
    try:
        got = other.get(AgentConfirmation, c.id)
        assert got is not None, "入口级 create_confirmation 应已提交，新连接可读"
        assert got.status == "pending"
    finally:
        other.close()


# ── helpers ───────────────────────────────────────────────────────────

def _setup_goal_plan(db, monkeypatch, project, session, tools):
    from app.services.goal_manager import get_or_create_goal

    goal = get_or_create_goal(
        db, session_id=session, description="审批幂等测试", project_id=project.id
    )
    _fixed_plan(monkeypatch, "", tools)
    plan, report = planner_mod.build_and_save_plan(
        db, goal_id=goal.goal_id, description="审批幂等测试", project_id=project.id
    )
    assert report.passed, report.errors
    return goal, plan
