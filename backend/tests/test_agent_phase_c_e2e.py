"""Phase C C9：端到端验收门禁。

覆盖 11 个典型场景：无剧本、未解析、部分完成、Job 失败/丢失、改目标、
切项目、重复请求、角色版本变化、预算、部分失败重试、compose/export 双审批。

测试环境复用 Phase B B10：tmp 库 + media + render mock + agent_runtime_chat_enabled。
推进方式：直接调用 agent_runtime.run_agent_loop（GoalSpec 为唯一输入），
Job 由测试代码按 queued 状态逐个执行（单测环境没有 worker 进程）。
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta

import pytest
from sqlalchemy import select

from app.models import (
    Asset,
    Character,
    Composition,
    Export,
    Job,
    ParseVersion,
    Project,
    Shot,
    Workflow,
    ids,
)
from app.models.agent import AgentConfirmation
from app.services import goal_budget
from app.services.agent_resume import process_marked, sweep
from app.services.goal_spec import GoalBudgetSpec
from tests.scenarios.harness import (  # noqa: F401
    _approve,
    _asset_job_count,
    _drive,
    _fail_job,
    _fake_compose,
    _fake_export,
    _fake_parse,
    _goal_payload,
    _goals,
    _job_types,
    _last_reply,
    _latest_plan,
    _media_dir,
    _pending_confirmations,
    _queued_jobs,
    _run_goal,
    _seed,
    _session,
    _spec,
    env,
)


def test_s2_no_script_waits_for_script(env):  # noqa: F811
    """无剧本 + 生成分镜视频 → waiting_user，要求上传/粘贴剧本，不建 Job/审批。"""
    client, factory = env["client"], env["factory"]
    project_id = _seed(factory, script=False, parse=False)
    session_id = _session(client, project_id)

    res = _run_goal(factory, project_id, session_id, "帮我生成分镜视频", _spec("clips"))

    goal = _goals(factory, session_id)[-1]
    assert goal["lifecycle"] == "waiting_user"
    assert "剧本" in res.message
    assert _job_types(factory, project_id) == []
    assert _pending_confirmations(factory) == []


def test_s3_parse_confirm_then_keyframes(env):  # noqa: F811
    """有剧本未解析：analyze_script → confirm_parse → assets → keyframes 全链路完成。"""
    client, factory = env["client"], env["factory"]
    project_id = _seed(
        factory, script=True, parse=False, workflows=("image", "video"),
    )
    session_id = _session(client, project_id)

    _run_goal(factory, project_id, session_id, "生成分镜图", _spec("keyframes"))
    first = _goals(factory, session_id)[-1]
    assert first["lifecycle"] in ("waiting_job", "waiting_approval")
    assert "analyze_script" in [s["tool_name"] for s in _latest_plan(factory, first["id"])["steps"]]

    _drive(factory, project_id, parse_entities={"characters": 3, "shots": 2})

    goal = _goals(factory, session_id)[-1]
    assert goal["lifecycle"] == "completed", _last_reply(factory, session_id)
    reply = _last_reply(factory, session_id)
    assert "角色 3/3" in reply
    assert "分镜图 2/2" in reply

    db = factory()
    try:
        project = db.get(Project, project_id)
        pv = db.get(ParseVersion, project.current_parse_version_id)
        assert pv is not None and pv.status == "current"
        assert db.query(Shot).count() == 2
        assert db.query(Character).count() == 3
    finally:
        db.close()


def test_partial_project_reaches_clips(env):  # noqa: F811
    """已有 2 个资产不重复生成，只补缺失：目标 clips 完成。"""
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
    after = _job_types(factory, project_id)
    added = after[len(before):]
    assert added == ["generate_clip", "generate_clip"]
    assert "分镜视频 2/2" in _last_reply(factory, session_id)


def test_partial_failure_then_retry(env):  # noqa: F811
    """部分镜头失败 → 回复列出失败镜头；重试只补失败镜头并完成。"""
    client, factory = env["client"], env["factory"]
    project_id = _seed(
        factory, characters=1, character_assets=1, shots=2, keyframes=2,
        workflows=("image", "video"),
    )
    session_id = _session(client, project_id)

    _run_goal(factory, project_id, session_id, "生成分镜视频", _spec("clips"))
    _drive(factory, project_id, fail_clip_seq=2)

    goal = _goals(factory, session_id)[-1]
    assert goal["lifecycle"] in ("waiting_user", "partially_completed")
    assert "第 2 镜" in _last_reply(factory, session_id)

    clip_jobs_before = _job_types(factory, project_id).count("generate_clip")
    _run_goal(factory, project_id, session_id, "重试失败的镜头", _spec("clips"))
    _drive(factory, project_id)

    goal = _goals(factory, session_id)[-1]
    assert goal["lifecycle"] == "completed", _last_reply(factory, session_id)
    clip_jobs_after = _job_types(factory, project_id).count("generate_clip")
    assert clip_jobs_after == clip_jobs_before + 1


def test_lost_job_recovered_without_duplicate(env):  # noqa: F811
    """Job 丢失（worker_lost）→ 兜底扫描按真实状态收敛，不重复提交。"""
    client, factory = env["client"], env["factory"]
    project_id = _seed(
        factory, characters=1, character_assets=1, shots=1, keyframes=1,
        workflows=("image", "video"),
    )
    session_id = _session(client, project_id)

    _run_goal(factory, project_id, session_id, "生成分镜视频", _spec("clips"))
    _drive(factory, project_id, max_jobs=0, approve_without_execute=True)

    jobs = _queued_jobs(factory, project_id)
    assert len(jobs) == 1
    job_id = jobs[0][0]
    _fail_job(factory, job_id, "worker_lost")

    sweep(factory)
    process_marked(factory)

    goal = _goals(factory, session_id)[-1]
    assert goal["lifecycle"] in ("waiting_user", "partially_completed")
    assert _job_types(factory, project_id).count("generate_clip") == 1


def test_goal_change_supersedes_old_goal(env):  # noqa: F811
    """改目标：新 Goal 立即完成，旧 Goal superseded，在途 Job 不被取消。"""
    client, factory = env["client"], env["factory"]
    project_id = _seed(
        factory, characters=3, character_assets=3, shots=2,
        workflows=("image", "video"),
    )
    session_id = _session(client, project_id)

    _run_goal(factory, project_id, session_id, "生成分镜图", _spec("keyframes"))
    # 批准第一个镜头并执行，第二个镜头留在途（queued）
    _drive(factory, project_id, max_jobs=1)
    old = _goals(factory, session_id)[-1]
    old_plan = _latest_plan(factory, old["id"])
    queued = _queued_jobs(factory, project_id)
    if not queued:
        _drive(factory, project_id, max_jobs=0, approve_without_execute=True)
        queued = _queued_jobs(factory, project_id)
    assert queued, "应在途至少一个分镜图 Job"
    in_flight_job = queued[0][0]

    _run_goal(factory, project_id, session_id, "算了，先生成角色资产就行", _spec("assets"))

    goals = _goals(factory, session_id)
    assert len(goals) == 2
    assert goals[0]["id"] == old["id"]
    assert goals[0]["status"] == "superseded"
    assert goals[1]["lifecycle"] == "completed"
    db = factory()
    try:
        job = db.get(Job, in_flight_job)
        assert job is not None and job.status == "queued"
    finally:
        db.close()
    assert old_plan is not None


def test_switch_project_keeps_goals_isolated(env):  # noqa: F811
    """切项目：新项目推进不影响旧项目目标。"""
    client, factory = env["client"], env["factory"]
    project_a = _seed(factory, characters=1, character_assets=1, shots=1, keyframes=1)
    project_b = _seed(factory, script=False, parse=False)
    session_id = _session(client, project_a)

    _run_goal(factory, project_a, session_id, "生成角色资产", _spec("assets"))
    res_b = _run_goal(factory, project_b, session_id, "生成分镜图", _spec("keyframes"))

    goals = _goals(factory, session_id)
    assert len(goals) == 2
    assert goals[0]["project_id"] == project_a
    assert goals[0]["lifecycle"] == "completed"
    assert goals[1]["project_id"] == project_b
    assert goals[1]["lifecycle"] == "waiting_user"
    assert "剧本" in res_b.message


def test_duplicate_request_idempotent(env):  # noqa: F811
    """同一句话连发 3 次：1 个 Goal、无重复 Job。"""
    client, factory = env["client"], env["factory"]
    project_id = _seed(factory, characters=1, character_assets=1, shots=1, keyframes=1)
    session_id = _session(client, project_id)
    jobs_before = _job_types(factory, project_id).count("generate_keyframe")

    for _ in range(3):
        _run_goal(factory, project_id, session_id, "生成分镜图", _spec("keyframes"))
        _drive(factory, project_id)

    goals = _goals(factory, session_id)
    assert len(goals) == 1
    assert goals[0]["lifecycle"] == "completed"
    assert _job_types(factory, project_id).count("generate_keyframe") == jobs_before


def test_budget_limit_then_raise(env):  # noqa: F811
    """预算 5 个 Job：到上限停在 waiting_user，提高上限后继续完成。"""
    client, factory = env["client"], env["factory"]
    project_id = _seed(factory, characters=6, character_assets=0, shots=1)
    session_id = _session(client, project_id)
    spec = _spec("assets", budget=GoalBudgetSpec(max_jobs=5))

    _run_goal(factory, project_id, session_id, "生成角色资产", spec)
    _drive(factory, project_id)

    goal = _goals(factory, session_id)[-1]
    assert goal["lifecycle"] == "waiting_user"
    plan = _latest_plan(factory, goal["id"])
    assert any(
        s["error_code"] and "budget" in s["error_code"] for s in plan["steps"]
    )
    assert _asset_job_count(factory, project_id) == 5

    db = factory()
    try:
        payload, error = goal_budget.set_limits(
            db, goal["id"], max_jobs=20
        )
        assert error is None and payload
        db.commit()
    finally:
        db.close()

    _run_goal(factory, project_id, session_id, "生成角色资产", spec)
    _drive(factory, project_id)

    goal = _goals(factory, session_id)[-1]
    assert goal["lifecycle"] == "completed", _last_reply(factory, session_id)
    assert _asset_job_count(factory, project_id) == 6


def test_character_version_change_and_review_hint(env):  # noqa: F811
    """角色资产换版本：未生成的分镜用新资产，已生成的分镜被标记需复核。"""
    now = datetime.now()
    client, factory = env["client"], env["factory"]
    project_id = _seed(
        factory, characters=1, character_assets=1,
        character_asset_updated_at=now - timedelta(hours=2),
        shots=2, keyframes=1, keyframe_updated_at=now - timedelta(hours=2),
        workflows=("image", "video"),
    )
    session_id = _session(client, project_id)

    db = factory()
    try:
        for wf in db.query(Workflow).all():
            if wf.workflow_type == "image":
                wf.capabilities = {"reference_slots": ["ref_identity"]}
        for shot in db.query(Shot).order_by(Shot.seq).all():
            shot.image_prompt = "@角色1 站在客厅"
        db.commit()
    finally:
        db.close()

    _run_goal(factory, project_id, session_id, "生成分镜图", _spec("keyframes"))

    # 页面上重新生成角色定妆图：旧资产失效，新版本生效
    db = factory()
    try:
        char = db.query(Character).first()
        old_asset = db.get(Asset, char.portrait_asset_id)
        old_asset.validity = "stale"
        new_name = "c9_char_v2.png"
        (_media_dir() / new_name).write_bytes(b"x")
        new_asset = Asset(
            id=ids.asset_id(), project_id=project_id, asset_type="character",
            name="角色1定妆图 v2", version=2, file_path=new_name,
            validity="current", updated_at=datetime.now(),
        )
        db.add(new_asset)
        db.flush()
        char.portrait_asset_id = new_asset.id
        db.commit()
    finally:
        db.close()

    _drive(factory, project_id)

    goal = _goals(factory, session_id)[-1]
    assert goal["lifecycle"] == "completed", _last_reply(factory, session_id)
    reply = _last_reply(factory, session_id)
    assert "可能需要复核" in reply

    db = factory()
    try:
        clip_jobs = db.scalars(
            select(Job).where(
                Job.project_id == project_id, Job.job_type == "generate_keyframe"
            ).order_by(Job.created_at)
        ).all()
        assert clip_jobs
        assert any(
            "c9_char_v2.png" in json.dumps(j.params or {}, ensure_ascii=False)
            for j in clip_jobs
        )
        # 已生成的分镜图仍保留
        assert db.query(Asset).filter(
            Asset.project_id == project_id, Asset.asset_type == "keyframe",
            Asset.validity == "current",
        ).count() == 2
    finally:
        db.close()


def test_compose_and_export_need_two_approvals(env):  # noqa: F811
    """compose 与 export 各自审批；全部完成后生命周期 completed。"""
    client, factory = env["client"], env["factory"]
    project_id = _seed(
        factory, characters=1, character_assets=1, shots=1, keyframes=1, clips=1,
    )
    session_id = _session(client, project_id)

    _run_goal(factory, project_id, session_id, "生成成片并导出", _spec("export"))

    for _ in range(10):
        _drive(factory, project_id)
        goal = _goals(factory, session_id)[-1]
        if goal["lifecycle"] == "completed":
            break

    goal = _goals(factory, session_id)[-1]
    assert goal["lifecycle"] == "completed", _last_reply(factory, session_id)
    db = factory()
    try:
        approved_tools = {
            c.tool_name
            for c in db.query(AgentConfirmation).filter(
                AgentConfirmation.status == "approved",
                AgentConfirmation.tool_name.in_(("compose_video", "export_video")),
            )
        }
        assert approved_tools == {"compose_video", "export_video"}
        assert db.query(Composition).count() == 1
        assert db.query(Export).count() == 1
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
