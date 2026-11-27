"""C4 验收测试：基于状态的 Replan 与版本变化检测。"""
from __future__ import annotations

from datetime import datetime
from types import SimpleNamespace

from app.models import (
    Asset,
    Character,
    ParseVersion,
    Project,
    ScriptVersion,
    ids,
)
from app.services.goal_spec import GoalSpec, attach_goal_spec
from app.services.planner import (
    VersionChange,
    carry_over_steps,
    check_version_changes,
    collect_version_snapshot,
    plan_for_goal,
    save_plan,
    save_plan_steps,
    unit_step_still_valid,
)
from app.services.replanner import MAX_REPLAN_PER_GOAL, ReplanAction, replan_for_change


def _now():
    return datetime.now()


def _png(tmp_path, name: str = "a") -> str:
    f = tmp_path / f"{name}_{ids.asset_id()}.png"
    f.write_bytes(b"\x89PNG\r\n\x1a\n" + b"0" * 32)
    return str(f)


def _project(db, *, parse_status: str = "current") -> Project:
    p = Project(
        id=ids.project_id(),
        name="C4 重规划测试项目",
        aspect_ratio="9:16",
        creation_type="script",
        status="active",
        created_at=_now(),
        updated_at=_now(),
    )
    db.add(p)
    db.flush()
    sv = ScriptVersion(
        id=ids.script_version_id(),
        project_id=p.id,
        version=1,
        content_snapshot="剧本",
        content_hash="h1",
        created_at=_now(),
    )
    db.add(sv)
    db.flush()
    p.current_script_version_id = sv.id
    pv = ParseVersion(
        id=ids.parse_version_id(),
        project_id=p.id,
        script_version_id=sv.id,
        version=1,
        status=parse_status,
        created_at=_now(),
    )
    db.add(pv)
    db.flush()
    p.current_parse_version_id = pv.id
    db.commit()
    return p


def _character(db, project_id: str, name: str, tmp_path=None):
    ent = Character(id=ids.character_id(), project_id=project_id, name=name)
    db.add(ent)
    db.flush()
    if tmp_path is not None:
        asset = Asset(
            id=ids.asset_id(),
            project_id=project_id,
            asset_type="character",
            name=f"{name}-定妆图",
            version=1,
            validity="current",
            file_path=_png(tmp_path, "char"),
        )
        db.add(asset)
        db.flush()
        ent.portrait_asset_id = asset.id
    db.commit()
    return ent


def _goal_obj(goal_id: str, project_id: str):
    return SimpleNamespace(goal_id=goal_id, project_id=project_id)


def _goal_row(db, project_id: str, spec: GoalSpec | None = None):
    from app.models.agent import AgentGoal

    goal_id = ids.agent_goal_id()
    row = AgentGoal(
        id=goal_id,
        session_id=ids.agent_session_id(),
        project_id=project_id,
        description="做完这个项目的资产",
        goal_type="user_request",
        constraints=attach_goal_spec({}, spec) if spec is not None else {},
        status="active",
    )
    db.add(row)
    db.commit()
    return goal_id


def _step_keys(plan) -> list[str]:
    return [s.step_key for s in plan.steps]


def test_version_check_flags(tool_catalog_gate=None):
    from app.services.agent_runtime import _step_needs_version_check

    assert _step_needs_version_check("") is False
    assert _step_needs_version_check("project_overview") is False
    assert _step_needs_version_check("get_asset_generation_progress") is False
    # 产出型 / 高风险 / 审批申请型都要在生成前检测版本
    assert _step_needs_version_check("confirm_parse") is True
    assert _step_needs_version_check("run_generate") is True
    assert _step_needs_version_check("request_generate") is True


def test_snapshot_is_deterministic_and_stable(db, tmp_path):
    p = _project(db)
    _character(db, p.id, "A", tmp_path)

    first = collect_version_snapshot(db, p.id)
    second = collect_version_snapshot(db, p.id)
    assert first == second
    assert first["script"]["content_hash"] == "h1"
    assert first["counts"]["characters"] == 1
    assert check_version_changes(db, p.id, first) is None


def test_script_change_is_upstream_change(db, tmp_path):
    p = _project(db)
    snapshot = collect_version_snapshot(db, p.id)

    sv2 = ScriptVersion(
        id=ids.script_version_id(),
        project_id=p.id,
        version=2,
        content_snapshot="剧本 v2",
        content_hash="h2",
        created_at=_now(),
    )
    db.add(sv2)
    db.flush()
    p.current_script_version_id = sv2.id
    db.commit()

    change = check_version_changes(db, p.id, snapshot)
    assert change is not None
    assert change.kind == "upstream"
    assert change.reason == "upstream_version_changed"
    assert "剧本" in change.message


def test_new_asset_does_not_trigger_replan(db, tmp_path):
    p = _project(db)
    ent = _character(db, p.id, "待生成")
    snapshot = collect_version_snapshot(db, p.id)

    # 同一实体新增产物（实体绑定从 None 变为新资产）：生成本身的结果，不触发重规划
    asset = Asset(
        id=ids.asset_id(),
        project_id=p.id,
        asset_type="character",
        name="待生成-定妆图",
        version=1,
        validity="current",
        file_path=_png(tmp_path, "new"),
    )
    db.add(asset)
    db.flush()
    ent.portrait_asset_id = asset.id
    db.commit()

    assert check_version_changes(db, p.id, snapshot) is None


def test_invalidated_asset_triggers_replan(db, tmp_path):
    p = _project(db)
    ent = _character(db, p.id, "A", tmp_path)
    snapshot = collect_version_snapshot(db, p.id)

    asset = db.get(Asset, ent.portrait_asset_id)
    asset.validity = "deleted"
    db.commit()

    change = check_version_changes(db, p.id, snapshot)
    assert change is not None
    assert change.kind == "assets"
    assert change.reason == "asset_version_changed"
    assert asset.id in change.affected


def test_parse_confirm_status_change_does_not_trigger(db, tmp_path):
    """candidate → current 是确认流程的正常推进，不算版本变化。"""
    p = _project(db, parse_status="candidate")
    snapshot = collect_version_snapshot(db, p.id)

    pv = db.get(ParseVersion, p.current_parse_version_id)
    pv.status = "current"
    db.commit()

    assert check_version_changes(db, p.id, snapshot) is None


def test_unit_step_still_valid(db, tmp_path):
    p = _project(db)
    done = _character(db, p.id, "已有资产", tmp_path)
    missing = _character(db, p.id, "缺资产")

    assert unit_step_still_valid(db, p.id, f"assets:character:{done.id}") is True
    assert unit_step_still_valid(db, p.id, f"assets:character:{missing.id}") is False
    # 非阶段单元（例如只读确认步骤）不受阶段状态影响
    assert unit_step_still_valid(db, p.id, "complete:overview") is True


def test_carry_over_skips_invalidated_unit(db, tmp_path):
    p = _project(db)
    a = _character(db, p.id, "A")
    b = _character(db, p.id, "B")

    spec = GoalSpec(target_stage="assets")
    goal_id = _goal_row(db, p.id, spec)
    goal = _goal_obj(goal_id, p.id)

    old_plan = plan_for_goal(db, goal, spec)
    assert _step_keys(old_plan) == [f"assets:character:{a.id}", f"assets:character:{b.id}"]
    save_plan(db, old_plan)
    save_plan_steps(db, old_plan)
    db.commit()

    # A 曾经成功，但产物之后被删除（单元重新变为 missing）
    from app.models.agent import AgentPlanStep

    old_a_row = (
        db.query(AgentPlanStep)
        .filter(
            AgentPlanStep.plan_id == old_plan.plan_id,
            AgentPlanStep.step_key == f"assets:character:{a.id}",
        )
        .one()
    )
    old_a_row.status = "succeeded"
    old_a_row.result = {"data": {"ok": 1}}
    db.commit()

    new_plan = plan_for_goal(db, goal, spec)
    save_plan(db, new_plan)
    save_plan_steps(db, new_plan)
    db.commit()

    guarded = carry_over_steps(
        db,
        old_plan.plan_id,
        new_plan,
        still_valid=lambda row: unit_step_still_valid(db, p.id, row.step_key or ""),
    )
    assert guarded == []
    new_a_row = (
        db.query(AgentPlanStep)
        .filter(
            AgentPlanStep.plan_id == new_plan.plan_id,
            AgentPlanStep.step_key == f"assets:character:{a.id}",
        )
        .one()
    )
    assert new_a_row.status == "pending"


def test_replan_for_change_creates_revision(db, tmp_path):
    from app.models.agent import AgentPlan

    p = _project(db)
    _character(db, p.id, "A")
    _character(db, p.id, "B")
    spec = GoalSpec(target_stage="assets")
    goal_id = _goal_row(db, p.id, spec)

    from app.services.planner import build_and_save_plan

    plan, report = build_and_save_plan(
        db,
        goal_id=goal_id,
        description="补齐资产",
        project_id=p.id,
        spec=spec,
    )
    assert report.passed, report.errors
    assert plan.revision == 1

    # 剧本变化 → 触发版本变化重规划
    sv2 = ScriptVersion(
        id=ids.script_version_id(),
        project_id=p.id,
        version=2,
        content_snapshot="剧本 v2",
        content_hash="h2",
        created_at=_now(),
    )
    db.add(sv2)
    db.flush()
    p.current_script_version_id = sv2.id
    db.commit()

    change = check_version_changes(db, p.id, plan.metadata["snapshot_versions"])
    assert change is not None and change.kind == "upstream"

    decision = replan_for_change(
        db,
        plan_id=plan.plan_id,
        goal_id=goal_id,
        project_id=p.id,
        change=change,
    )
    assert decision.action == ReplanAction.REPLAN, decision.reason
    new_plan = decision.updated_plan
    assert new_plan is not None
    assert new_plan.revision == plan.revision + 1
    assert "剧本已变化" in decision.reason

    new_row = db.get(AgentPlan, new_plan.plan_id)
    assert new_row.parent_plan_id == plan.plan_id
    old_row = db.get(AgentPlan, plan.plan_id)
    assert old_row.status == "superseded"
    # 两个角色资产仍未生成，新计划继续列出
    assert len([k for k in _step_keys(new_plan) if k.startswith("assets:character:")]) == 2


def test_replan_for_change_stops_at_limit(db):
    from app.models.agent import AgentPlan

    goal_id = ids.agent_goal_id()
    parent = None
    for revision in range(1, MAX_REPLAN_PER_GOAL + 2):
        row = AgentPlan(
            id=ids.agent_plan_id(),
            goal_id=goal_id,
            revision=revision,
            status="superseded" if revision > 1 else "active",
            parent_plan_id=parent,
        )
        db.add(row)
        db.flush()
        parent = row.id
    db.commit()

    decision = replan_for_change(
        db,
        plan_id=parent,
        goal_id=goal_id,
        project_id=None,
        change=VersionChange(
            kind="upstream",
            reason="upstream_version_changed",
            message="剧本已变化",
        ),
    )
    assert decision.action == ReplanAction.FAIL
    assert "超过最大重规划次数" in decision.reason


def test_runtime_replans_before_generating_step(db, tmp_path, monkeypatch):
    """Runtime 在产出型步骤执行前发现版本变化 → 切换新计划并继续执行。"""
    from app.services import agent_runtime as runtime_mod
    from app.services import planner as planner_mod
    from app.services import replanner as replanner_mod
    from tests.agent_runtime_fixtures import fake_tool

    fake_tool(monkeypatch, "fake_c4_gen", returns={"ok": 1})
    # 聚焦 Runtime 接入逻辑：门禁判断在其它用例覆盖
    monkeypatch.setattr(runtime_mod, "_step_needs_version_check", lambda name: True)

    p = _project(db)
    _character(db, p.id, "A")
    goal_id = _goal_row(db, p.id)
    from app.services.goal_manager import get_goal_by_id

    goal = get_goal_by_id(db, goal_id)
    assert goal is not None

    stale = collect_version_snapshot(db, p.id)
    sv2 = ScriptVersion(
        id=ids.script_version_id(),
        project_id=p.id,
        version=2,
        content_snapshot="剧本 v2",
        content_hash="h2",
        created_at=_now(),
    )
    db.add(sv2)
    db.flush()
    p.current_script_version_id = sv2.id
    db.commit()

    plan = planner_mod.Plan(
        plan_id=planner_mod.agent_plan_id(),
        goal_id=goal_id,
        revision=1,
        metadata={
            "description": "生成资产",
            "project_id": p.id,
            "snapshot_versions": stale,
        },
    )
    plan.steps.append(
        planner_mod.PlanStep(
            step_key="gen:1",
            tool_name="fake_c4_gen",
            description="生成资产",
            args={},
            estimated_timeout=30,
        )
    )
    save_plan(db, plan)
    save_plan_steps(db, plan)
    db.commit()

    def _rebuild(db_, *, goal_id, description, project_id=None, previous_plan=None, spec=None):
        new_plan = planner_mod.Plan(
            plan_id=planner_mod.agent_plan_id(),
            goal_id=goal_id,
            revision=(previous_plan.revision + 1) if previous_plan else 1,
            metadata={
                "description": description,
                "project_id": project_id,
                "snapshot_versions": collect_version_snapshot(db_, project_id),
            },
        )
        new_plan.steps.append(
            planner_mod.PlanStep(
                step_key="gen:1",
                tool_name="fake_c4_gen",
                description="生成资产",
                args={},
                estimated_timeout=30,
            )
        )
        report = planner_mod.validate_plan(new_plan, project_id=project_id)
        if report.passed:
            planner_mod.save_plan(db_, new_plan, supersede_previous=True)
            planner_mod.save_plan_steps(db_, new_plan)
        return new_plan, report

    monkeypatch.setattr(replanner_mod, "build_and_save_plan", _rebuild)

    events: list[tuple[str, dict]] = []
    result = runtime_mod._run_plan_loop(
        db,
        goal=goal,
        plan=plan,
        session_id="c4",
        project_id=p.id,
        progress_callback=lambda ev_type, payload: events.append((ev_type, payload)),
    )

    assert result["status"] == "completed", (result, events)
    replanned = [payload for ev_type, payload in events if ev_type == "plan_replanned"]
    assert len(replanned) == 1
    assert replanned[0]["parent_plan_id"] == plan.plan_id
    assert replanned[0]["revision"] == 2
    assert replanned[0]["change"]["kind"] == "upstream"
    assert result["completed_steps"] == 1
