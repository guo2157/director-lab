"""Phase F F8 验收：agent_doctor 只读诊断 / 安全修复 / 心跳 / CLI 包装。"""
from __future__ import annotations

import json
import threading
import time
from datetime import datetime, timedelta

from sqlalchemy import select

from app.models import Asset
from app.models.agent import (
    AgentConfirmation,
    AgentExecutionLog,
    AgentGoal,
    AgentPlan,
    AgentPlanStep,
)
from app.services import agent_doctor, agent_resume
from app.services import planner as planner_mod
from app.models import ids
from tests.agent_runtime_fixtures import fake_tool, mk_job, mk_project


def _goal(db, project_id: str, *, stale: datetime, **kwargs) -> AgentGoal:
    goal = AgentGoal(
        id=ids.agent_goal_id(),
        session_id=f"sess-{ids.agent_goal_id()[:8]}",
        project_id=project_id,
        description="F8 doctor 测试目标",
        goal_type="user_request",
        status=kwargs.pop("status", "active"),
        lifecycle_state=kwargs.pop("lifecycle_state", "waiting_job"),
        locked_until=kwargs.pop("locked_until", None),
        last_tick_at=stale,
        created_at=stale,
        updated_at=stale,
        **kwargs,
    )
    db.add(goal)
    db.flush()
    return goal


def _plan(db, goal_id: str, *, stale: datetime, status: str = "active") -> AgentPlan:
    plan = AgentPlan(
        id=ids.agent_plan_id(),
        goal_id=goal_id,
        revision=1,
        plan_json={"steps": []},
        status=status,
        created_at=stale,
        updated_at=stale,
    )
    db.add(plan)
    db.flush()
    return plan


def _step(
    db,
    plan: AgentPlan,
    index: int,
    *,
    status: str,
    stale: datetime,
    step_type: str = "tool_call",
    tool_name: str = "doctor_test_tool",
    args: dict | None = None,
    job_id: str | None = None,
    confirmation_id: str | None = None,
    started_at: datetime | None = None,
    timeout_seconds: int = 600,
) -> AgentPlanStep:
    step = AgentPlanStep(
        id=ids.agent_plan_step_id(),
        task_id="",
        step_index=index,
        step_type=step_type,
        tool_name=tool_name,
        args=args or {},
        status=status,
        created_at=stale,
        updated_at=stale,
        plan_id=plan.id,
        step_key=f"s{index}",
        job_id=job_id,
        confirmation_id=confirmation_id,
        started_at=started_at,
        timeout_seconds=timeout_seconds,
    )
    db.add(step)
    db.flush()
    return step


def _stale_fixture(db, tmp_path, *, now: datetime):
    stale = now - timedelta(hours=8)
    project = mk_project(db, with_assets=1)
    asset = db.scalars(select(Asset).where(Asset.project_id == project.id)).first()
    asset.review_status = "approved"

    goal = _goal(
        db,
        project.id,
        stale=stale,
        lifecycle_state="waiting_job",
        locked_until=now - timedelta(hours=1),
    )
    plan = _plan(db, goal.id, stale=stale)

    job = mk_job(db, project.id, status="succeeded")
    job_step = _step(db, plan, 0, status="waiting_job", stale=stale, job_id=job.id)

    confirmation = AgentConfirmation(
        id=ids.agent_confirmation_id(),
        kind="tool_approval",
        tool_name="doctor_test_tool",
        args={},
        status="approved",
        session_id=goal.session_id,
        project_id=project.id,
    )
    db.add(confirmation)
    db.flush()
    approval_step = _step(
        db,
        plan,
        1,
        status="waiting_approval",
        stale=stale,
        confirmation_id=confirmation.id,
    )

    review_step = _step(
        db,
        plan,
        2,
        status="waiting_approval",
        stale=stale,
        step_type="review_gate",
        tool_name="review_gate",
        args={"review_targets": [{"asset_id": asset.id}]},
    )

    running_step = _step(
        db,
        plan,
        3,
        status="running",
        stale=stale,
        started_at=stale,
        timeout_seconds=60,
    )

    # 不应被报告：终态 Goal、以及刚有进展的 Goal
    _goal(db, project.id, stale=stale, status="completed", lifecycle_state="completed")
    fresh_goal = _goal(
        db,
        project.id,
        stale=now,
        lifecycle_state="waiting_job",
    )
    fresh_plan = _plan(db, fresh_goal.id, stale=now)
    _step(db, fresh_plan, 0, status="waiting_job", stale=now)

    db.commit()
    return {
        "project": project,
        "asset": asset,
        "goal": goal,
        "plan": plan,
        "job": job,
        "job_step": job_step,
        "confirmation": confirmation,
        "approval_step": approval_step,
        "review_step": review_step,
        "running_step": running_step,
    }


def test_doctor_read_only_reports_without_modifying(db, rt_sessionmaker, tmp_path):
    now = datetime.now()
    fx = _stale_fixture(db, tmp_path, now=now)
    goal_id = fx["goal"].id

    report = agent_doctor.run_doctor(
        rt_sessionmaker, fix=False, hours=6, now=now, data_dir=str(tmp_path)
    )
    assert report["mode"] == "read_only"
    assert "fixes" not in report
    assert report["summary"]["stale_goals"] == 1, report["summary"]
    assert report["summary"]["fixable_goals"] == 1
    stale = report["stale_goals"][0]
    assert stale["goal_id"] == goal_id
    codes = {r["code"] for r in stale["reasons"]}
    assert {
        "job_terminal_step_waiting",
        "approval_resolved_step_waiting",
        "review_resolved_step_waiting",
        "step_running_timeout",
        "goal_lock_expired",
    } <= codes, codes

    # 只读：不改状态、不写 manual 执行日志
    db.expire_all()
    goal = db.get(AgentGoal, goal_id)
    assert goal.locked_until is not None
    for key in ("job_step", "approval_step", "review_step"):
        step = db.get(AgentPlanStep, fx[key].id)
        assert step.resume_requested_at is None
        assert step.resume_reason is None
    running = db.get(AgentPlanStep, fx["running_step"].id)
    assert running.status == "running"
    assert running.retry_count == 0
    assert (
        db.scalars(
            select(AgentExecutionLog).where(AgentExecutionLog.tool_name == "agent_doctor")
        ).all()
        == []
    )

    text = agent_doctor.format_report(report)
    assert "只读" in text and goal_id in text
    parsed = json.loads(agent_doctor.report_json(report))
    assert parsed["summary"]["stale_goals"] == 1


def test_doctor_fix_only_safe_actions_and_logs_manual(db, rt_sessionmaker, tmp_path):
    now = datetime.now()
    fx = _stale_fixture(db, tmp_path, now=now)
    goal_id = fx["goal"].id

    report = agent_doctor.run_doctor(
        rt_sessionmaker, fix=True, hours=6, now=now, data_dir=str(tmp_path)
    )
    fixes = report["fixes"]
    actions = {e["action"] for e in fixes["events"]}
    assert {
        "mark_job_resume",
        "mark_approval_resume",
        "mark_review_resume",
        "reclaim_stale_step",
        "release_expired_lock",
    } <= actions, actions
    assert fixes["logs_written"] == len(fixes["events"]) == 5

    db.expire_all()
    goal = db.get(AgentGoal, goal_id)
    assert goal.locked_until is None
    job_step = db.get(AgentPlanStep, fx["job_step"].id)
    assert job_step.status == "waiting_job"
    assert job_step.resume_requested_at is not None
    assert job_step.resume_reason == "sweep"
    approval_step = db.get(AgentPlanStep, fx["approval_step"].id)
    assert approval_step.resume_requested_at is not None
    assert approval_step.resume_reason == "sweep"
    review_step = db.get(AgentPlanStep, fx["review_step"].id)
    assert review_step.resume_requested_at is not None
    assert review_step.resume_reason == "review_changed"
    running = db.get(AgentPlanStep, fx["running_step"].id)
    assert running.status == "pending"
    assert running.retry_count == 1
    assert running.started_at is None

    # 业务数据不得被 doctor 改动
    assert db.get(type(fx["job"]), fx["job"].id).status == "succeeded"
    assert db.get(AgentConfirmation, fx["confirmation"].id).status == "approved"
    assert db.get(Asset, fx["asset"].id).review_status == "approved"

    logs = db.scalars(
        select(AgentExecutionLog).where(AgentExecutionLog.tool_name == "agent_doctor")
    ).all()
    assert len(logs) == 5
    assert all(log.trigger == "manual" for log in logs)
    assert all(log.status == "doctor_fix" for log in logs)
    assert all(log.goal_id == goal_id for log in logs)
    assert {log.input.get("action") for log in logs} == actions

    # 修复后再体检：不再有可自动修复项（恢复标记/待 Worker 认领属正常过渡态）
    after = agent_doctor.run_doctor(
        rt_sessionmaker, fix=False, hours=6, now=now, data_dir=str(tmp_path)
    )
    assert after["summary"]["fixable_goals"] == 0, after["stale_goals"]


def _plan_with_fake_tool(monkeypatch, tools):
    def _build(db_, *, goal_id, description, project_id=None, previous_plan=None):
        plan = planner_mod.Plan(
            plan_id=planner_mod.agent_plan_id(),
            goal_id=goal_id,
            revision=(previous_plan.revision + 1) if previous_plan else 1,
            metadata={"description": description, "project_id": project_id},
        )
        for idx, name in enumerate(tools):
            plan.steps.append(
                planner_mod.PlanStep(
                    step_key=f"s{idx}",
                    tool_name=name,
                    description=f"步骤 {idx}",
                    args={},
                    depends_on=[f"s{idx - 1}"] if idx else [],
                    estimated_timeout=30,
                )
            )
        report = planner_mod.validate_plan(plan, project_id=project_id)
        if report.passed:
            planner_mod.save_plan(db_, plan, supersede_previous=True)
            planner_mod.save_plan_steps(db_, plan)
        return plan, report

    monkeypatch.setattr(planner_mod, "build_and_save_plan", _build)


def test_doctor_fix_then_worker_resume_advances_goal(db, rt_sessionmaker, monkeypatch):
    from app.services.goal_manager import get_or_create_goal

    project = mk_project(db, with_script=True, with_parse=True)
    db.commit()
    fake_tool(monkeypatch, "f8_doctor_tool", returns={"ok": 1})
    _plan_with_fake_tool(monkeypatch, ["f8_doctor_tool"])
    goal = get_or_create_goal(
        db, session_id="f8doctor", description="F8 恢复推进", project_id=project.id
    )
    plan, report = planner_mod.build_and_save_plan(
        db, goal_id=goal.goal_id, description="F8 恢复推进", project_id=project.id
    )
    assert report.passed, report.errors
    db.commit()

    step = db.scalars(
        select(AgentPlanStep).where(AgentPlanStep.plan_id == plan.plan_id)
    ).first()
    job = mk_job(db, project.id, status="succeeded")
    stale = datetime.now() - timedelta(hours=8)
    step.status = "waiting_job"
    step.job_id = job.id
    step.created_at = stale
    step.updated_at = stale
    plan_row = db.get(AgentPlan, plan.plan_id)
    plan_row.updated_at = stale
    goal_row = db.get(AgentGoal, goal.goal_id)
    goal_row.last_tick_at = stale
    goal_row.updated_at = stale
    db.commit()

    report = agent_doctor.run_doctor(rt_sessionmaker, fix=True, hours=6, now=datetime.now())
    assert report["summary"]["stale_goals"] == 1
    assert any(
        r["code"] == "job_terminal_step_waiting"
        for r in report["stale_goals"][0]["reasons"]
    )
    assert "mark_job_resume" in {e["action"] for e in report["fixes"]["events"]}

    processed = agent_resume.process_marked(rt_sessionmaker)
    assert processed == 1
    db.expire_all()
    assert db.get(AgentPlanStep, step.id).status == "succeeded"


def test_heartbeat_json_and_legacy_compat(tmp_path):
    from app.services.agent_heartbeat import read_heartbeat_file, write_heartbeat

    path = tmp_path / "worker_heartbeat"
    path.write_text("1234.5", encoding="utf-8")
    assert read_heartbeat_file(path) == {"worker": 1234.5}

    write_heartbeat("worker", 2000.0, path=path)
    write_heartbeat("agent_resume", 2001.0, path=path)
    assert read_heartbeat_file(path) == {"worker": 2000.0, "agent_resume": 2001.0}


def test_resume_loop_writes_agent_resume_heartbeat(monkeypatch, rt_sessionmaker):
    import app.services.agent_heartbeat as heartbeat_mod
    import app.services.agent_resume as resume_mod

    calls: list[str] = []
    monkeypatch.setattr(
        heartbeat_mod,
        "write_heartbeat",
        lambda component, *a, **kw: calls.append(component),
    )
    monkeypatch.setattr(resume_mod, "sweep", lambda *a, **kw: {})
    monkeypatch.setattr(resume_mod, "process_marked", lambda *a, **kw: 0)
    monkeypatch.setattr(
        "app.services.experience_miner.mine_if_due", lambda *a, **kw: None
    )

    stop = threading.Event()
    thread = threading.Thread(
        target=resume_mod.run_resume_loop,
        args=(stop, rt_sessionmaker),
        kwargs={"poll_interval": 0.02, "sweep_interval": 3600},
        daemon=True,
    )
    thread.start()
    time.sleep(0.15)
    stop.set()
    thread.join(timeout=5)
    assert not thread.is_alive()
    assert "agent_resume" in calls


def test_health_exposes_agent_resume_last_beat(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient

    from app.main import app
    from app.services.agent_heartbeat import write_heartbeat
    from app.worker import scheduler

    hb = tmp_path / "worker_heartbeat"
    monkeypatch.setattr(scheduler, "heartbeat_path", lambda: hb)
    write_heartbeat("worker", time.time(), path=hb)
    write_heartbeat("agent_resume", time.time(), path=hb)

    body = TestClient(app).get("/api/health").json()
    assert body["worker"] == "ok"
    assert body["worker_last_beat"] is not None
    assert body["agent_resume_last_beat"] is not None


def test_script_cli_defaults_to_read_only(monkeypatch, capsys):
    from scripts import agent_doctor as cli

    seen: dict = {}

    def _fake_run_doctor(*, fix=False, hours=6.0, **kw):
        seen.update(fix=fix, hours=hours)
        return {
            "mode": "read_only",
            "generated_at": "2026-01-01 00:00:00",
            "threshold_hours": hours,
            "heartbeat": {"agent_resume_status": "ok"},
            "warnings": [],
            "summary": {"non_terminal_goals": 0, "stale_goals": 0, "fixable_goals": 0},
            "stale_goals": [],
        }

    monkeypatch.setattr(cli, "run_doctor", _fake_run_doctor)
    assert cli.main([]) == 0
    assert seen == {"fix": False, "hours": 6.0}
    out = capsys.readouterr().out
    assert "只读" in out
    assert "没有超过阈值的非终态 Goal" in out

    assert cli.main(["--fix", "--hours", "2", "--json"]) == 0
    assert seen == {"fix": True, "hours": 2.0}
    body = json.loads(capsys.readouterr().out)
    assert body["mode"] == "read_only"


def test_desktop_doctor_cli_writes_log(tmp_path, monkeypatch):
    from app import desktop
    from app.services import agent_doctor as doctor_mod

    args = desktop._parse_args(["--agent-doctor", "--fix", "--hours", "3", "--json"])
    assert args.agent_doctor is True
    assert args.doctor_fix is True
    assert args.doctor_hours == 3.0
    assert args.doctor_json is True

    sample = {
        "mode": "fix",
        "generated_at": "2026-01-01 00:00:00",
        "threshold_hours": 3.0,
        "heartbeat": {},
        "warnings": [],
        "summary": {},
        "stale_goals": [],
        "fixes": {"events": [], "logs_written": 0, "sweep": {}},
    }
    monkeypatch.setattr(doctor_mod, "run_doctor", lambda **kw: sample)
    rc = desktop._run_agent_doctor(tmp_path, args)
    assert rc == 0
    log_path = tmp_path / "logs" / "agent_doctor.log"
    assert log_path.exists()
    assert '"mode": "fix"' in log_path.read_text(encoding="utf-8")
