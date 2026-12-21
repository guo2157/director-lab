"""Phase C C9：端到端验收门禁。

覆盖 11 个典型场景：无剧本、未解析、部分完成、Job 失败/丢失、改目标、
切项目、重复请求、角色版本变化、预算、部分失败重试、compose/export 双审批。

测试环境复用 Phase B B10：tmp 库 + media + render mock + agent_runtime_chat_enabled。
推进方式：直接调用 agent_runtime.run_agent_loop（GoalSpec 为唯一输入），
Job 由测试代码按 queued 状态逐个执行（单测环境没有 worker 进程）。
"""

from __future__ import annotations

import pytest

import json
from datetime import datetime, timedelta

from sqlalchemy import select

from app.models import (
    Asset,
    Character,
    Composition,
    Export,
    Job,
    ParseVersion,
    Project,
    Scene,
    ScriptVersion,
    Shot,
    Workflow,
    ids,
)
from app.models.agent import (
    AgentConfirmation,
    AgentGoal,
    AgentMessage,
    AgentPlan,
    AgentPlanStep,
)
from app.services import agent_runtime, approvals, goal_budget
from app.services.agent_resume import process_marked, sweep
from app.services.goal_spec import GoalBudgetSpec, GoalScope, GoalSpec
from tests.test_agent_phase_b_e2e import (
    _media_dir,
    _session,
    env,  # noqa: F401
)

# ── 工具 ──────────────────────────────────────────────────────────────


def _spec(target: str, *, budget: GoalBudgetSpec | None = None) -> GoalSpec:
    return GoalSpec(target_stage=target, scope=GoalScope(), budget=budget)


def _seed(
    factory,
    *,
    characters: int = 0,
    character_assets: int = 0,
    character_asset_updated_at: datetime | None = None,
    shots: int = 1,
    keyframes: int = 0,
    keyframe_updated_at: datetime | None = None,
    clips: int = 0,
    script: bool = True,
    parse: bool = True,
    scene_asset: bool = True,
    workflows: tuple[str, ...] = ("image", "video"),
) -> str:
    """构造项目。parse=False 时不创建解析版本与场景/镜头（模拟「有剧本未解析」）。"""
    if not parse:
        shots = 0
        keyframes = 0
        clips = 0
        characters = 0
        character_assets = 0
    media = _media_dir()
    now = datetime.now()
    db = factory()
    try:
        project = Project(
            id=ids.project_id(),
            name="C9 项目",
            aspect_ratio="9:16",
            creation_type="script",
            status="active",
            created_at=now,
            updated_at=now,
        )
        db.add(project)
        db.flush()

        if script:
            sv = ScriptVersion(
                id=ids.script_version_id(),
                project_id=project.id,
                version=1,
                content_snapshot="第一场 日 内 客厅\n角色A：你好。",
                content_hash="c9-script-hash",
                created_at=now,
            )
            db.add(sv)
            db.flush()
            project.current_script_version_id = sv.id

        if parse:
            pv = ParseVersion(
                id=ids.parse_version_id(),
                project_id=project.id,
                script_version_id=project.current_script_version_id,
                version=1,
                status="current",
                created_at=now,
            )
            db.add(pv)
            db.flush()
            project.current_parse_version_id = pv.id
            db.add(
                Job(
                    id=ids.job_id(),
                    project_id=project.id,
                    job_type="parse",
                    status="succeeded",
                    created_at=now,
                    finished_at=now,
                )
            )

            scene = Scene(
                id=ids.scene_id(), project_id=project.id, episode=1, seq=1,
                title="客厅",
            )
            db.add(scene)
            db.flush()
            if scene_asset:
                name = "c9_baseline.png"
                (media / name).write_bytes(b"x")
                baseline = Asset(
                    id=ids.asset_id(), project_id=project.id, asset_type="scene",
                    name="客厅基准图", version=1, file_path=name, validity="current",
                    updated_at=now,
                )
                db.add(baseline)
                db.flush()
                scene.baseline_asset_id = baseline.id

            shot_ids: list[str] = []
            for idx in range(shots):
                shot = Shot(
                    id=ids.shot_id(), scene_id=scene.id, episode=1, seq=idx + 1,
                    shot_kind="normal", duration=3,
                )
                db.add(shot)
                db.flush()
                shot_ids.append(shot.id)

            for idx in range(characters):
                char = Character(
                    id=ids.character_id(), project_id=project.id, name=f"角色{idx + 1}"
                )
                db.add(char)
                db.flush()
                if idx < character_assets:
                    name = f"c9_char_{idx + 1}.png"
                    (media / name).write_bytes(b"x")
                    asset = Asset(
                        id=ids.asset_id(), project_id=project.id, asset_type="character",
                        name=f"角色{idx + 1}定妆图", version=1, file_path=name,
                        validity="current",
                        updated_at=character_asset_updated_at or now,
                    )
                    db.add(asset)
                    db.flush()
                    char.portrait_asset_id = asset.id

            for idx, shot_id in enumerate(shot_ids[:keyframes]):
                job = Job(
                    id=ids.job_id(), project_id=project.id, shot_id=shot_id,
                    job_type="generate_keyframe", status="succeeded",
                    created_at=now, finished_at=now,
                )
                db.add(job)
                db.flush()
                name = f"c9_keyframe_{idx + 1}.png"
                (media / name).write_bytes(b"x")
                db.add(
                    Asset(
                        id=ids.asset_id(), project_id=project.id, asset_type="keyframe",
                        name=f"分镜图{idx + 1}", version=1, file_path=name,
                        validity="current", source_job_id=job.id,
                        updated_at=keyframe_updated_at or now,
                    )
                )

            for idx, shot_id in enumerate(shot_ids[:clips]):
                job = Job(
                    id=ids.job_id(), project_id=project.id, shot_id=shot_id,
                    job_type="generate_clip", status="succeeded",
                    created_at=now, finished_at=now,
                )
                db.add(job)
                db.flush()
                name = f"c9_clip_{idx + 1}.mp4"
                (media / name).write_bytes(b"x")
                db.add(
                    Asset(
                        id=ids.asset_id(), project_id=project.id, asset_type="clip",
                        name=f"分镜视频{idx + 1}", version=1, file_path=name,
                        validity="current", source_job_id=job.id,
                    )
                )

        if "image" in workflows:
            db.add(
                Workflow(
                    id=ids.workflow_id(), name="C9 图像工作流",
                    workflow_type="image", is_default=True, is_builtin=True, version=1,
                    definition={
                        "1": {
                            "class_type": "EmptyLatentImage",
                            "_meta": {"title": "$width, $height"},
                            "inputs": {"width": 512, "height": 288, "batch_size": 1},
                        },
                        "2": {
                            "class_type": "SaveImage",
                            "_meta": {"title": "$output.cover"},
                            "inputs": {"images": ["1", 0]},
                        },
                    },
                )
            )
        if "video" in workflows:
            db.add(
                Workflow(
                    id=ids.workflow_id(), name="C9 视频工作流",
                    workflow_type="video", is_default=True, is_builtin=True, version=1,
                    definition={
                        "1": {
                            "class_type": "LoadVideo",
                            "_meta": {"title": "LoadVideo"},
                            "inputs": {},
                        },
                        "2": {
                            "class_type": "SaveVideo",
                            "_meta": {"title": "$output.clip"},
                            "inputs": {},
                        },
                    },
                )
            )
        db.commit()
        return project.id
    finally:
        db.close()


def _run_goal(factory, project_id, session_id, text, spec: GoalSpec | None = None):
    db = factory()
    try:
        result = agent_runtime.run_agent_loop(
            db,
            session_id=session_id,
            description=text,
            project_id=project_id,
            spec=spec,
            max_steps=50,
        )
        db.commit()
        return result
    finally:
        db.close()


def _pending_confirmations(factory) -> list[str]:
    db = factory()
    try:
        return [
            row.id
            for row in db.scalars(
                select(AgentConfirmation).where(AgentConfirmation.status == "pending")
            ).all()
        ]
    finally:
        db.close()


def _approve(factory, confirmation_id: str) -> None:
    db = factory()
    try:
        approvals.resolve_confirmation(db, confirmation_id=confirmation_id, approve=True)
        db.commit()
    finally:
        db.close()


def _queued_jobs(factory, project_id: str) -> list[tuple[str, str]]:
    db = factory()
    try:
        return [
            (j.id, j.job_type)
            for j in db.scalars(
                select(Job)
                .where(Job.project_id == project_id, Job.status == "queued")
                .order_by(Job.created_at)
            ).all()
        ]
    finally:
        db.close()


def _job_types(factory, project_id: str) -> list[str]:
    db = factory()
    try:
        return [
            j.job_type
            for j in db.scalars(
                select(Job)
                .where(Job.project_id == project_id)
                .order_by(Job.created_at)
            ).all()
        ]
    finally:
        db.close()


def _asset_job_count(factory, project_id: str) -> int:
    """公共资产生成 Job 数（job_type=generate_keyframe 且无 shot_id，与 run_generate 口径一致）。"""
    db = factory()
    try:
        return (
            db.query(Job)
            .filter(
                Job.project_id == project_id,
                Job.job_type == "generate_keyframe",
                Job.shot_id.is_(None),
            )
            .count()
        )
    finally:
        db.close()


def _fail_job(factory, job_id: str, message: str) -> None:
    from app.services.task_orchestrator import mark_agent_steps_for_job

    db = factory()
    try:
        job = db.get(Job, job_id)
        job.status = "failed"
        job.error_code = "worker_lost"
        job.error_message = message
        job.finished_at = datetime.now()
        db.flush()
        mark_agent_steps_for_job(db, job_id)
        db.commit()
    finally:
        db.close()


def _fake_parse(factory, job_id: str, *, characters: int, shots: int) -> None:
    """模拟 parse Job：生成候选 ParseVersion 与基础实体（确认后转 current）。"""
    from app.services.task_orchestrator import mark_agent_steps_for_job

    now = datetime.now()
    db = factory()
    try:
        job = db.get(Job, job_id)
        project = db.get(Project, job.project_id)
        pv = ParseVersion(
            id=ids.parse_version_id(), project_id=project.id,
            script_version_id=project.current_script_version_id,
            version=1, status="candidate", created_at=now,
        )
        db.add(pv)
        db.flush()
        scene = Scene(
            id=ids.scene_id(), project_id=project.id, episode=1, seq=1, title="客厅",
        )
        db.add(scene)
        db.flush()
        shot_ids = []
        for idx in range(shots):
            shot = Shot(
                id=ids.shot_id(), scene_id=scene.id, episode=1, seq=idx + 1,
                shot_kind="normal", duration=3,
            )
            db.add(shot)
            db.flush()
            shot_ids.append(shot.id)
        for idx in range(characters):
            db.add(
                Character(
                    id=ids.character_id(), project_id=project.id, name=f"角色{idx + 1}"
                )
            )
        job.status = "succeeded"
        job.result = {"parse_version_id": pv.id, "episode_start": 1, "episode_count": 1}
        job.finished_at = now
        db.flush()
        mark_agent_steps_for_job(db, job_id)
        db.commit()
    finally:
        db.close()


def _fake_compose(factory, job_id: str) -> None:
    from app.services.task_orchestrator import mark_agent_steps_for_job

    now = datetime.now()
    db = factory()
    try:
        job = db.get(Job, job_id)
        project_id = job.project_id
        name = "c9_compose.mp4"
        (_media_dir() / name).write_bytes(b"x")
        episode = (job.params or {}).get("episode") or 1
        db.add(
            Composition(
                id=ids.composition_id(), project_id=project_id, episode=episode,
                status="done", stale=False, file_path=name, duration=6.0,
                created_at=now,
            )
        )
        job.status = "succeeded"
        job.result = {"file_path": name}
        job.finished_at = now
        db.flush()
        mark_agent_steps_for_job(db, job_id)
        db.commit()
    finally:
        db.close()


def _fake_export(factory, job_id: str) -> None:
    from app.services.task_orchestrator import mark_agent_steps_for_job

    now = datetime.now()
    db = factory()
    try:
        job = db.get(Job, job_id)
        project_id = job.project_id
        composition = db.scalars(
            select(Composition)
            .where(Composition.project_id == project_id)
            .order_by(Composition.created_at.desc())
        ).first()
        db.add(
            Export(
                id=ids.export_id(), project_id=project_id,
                composition_id=composition.id, format="mp4", status="succeeded",
                file_name="c9_export.mp4", size=1024, created_at=now,
            )
        )
        job.status = "succeeded"
        job.result = {"file_name": "c9_export.mp4"}
        job.finished_at = now
        db.flush()
        mark_agent_steps_for_job(db, job_id)
        db.commit()
    finally:
        db.close()


def _drive(
    factory,
    project_id: str,
    *,
    approve: bool = True,
    max_jobs: int | None = None,
    approve_without_execute: bool = False,
    fail_clip_seq: int | None = None,
    parse_entities: dict | None = None,
) -> int:
    """推进项目下所有可执行环节，返回执行过的 Job 数。"""
    from app.worker.executor import execute_generate_job

    executed = 0
    for _ in range(80):
        changed = False
        if process_marked(factory):
            changed = True

        cids = _pending_confirmations(factory)
        if (
            approve
            and cids
            and (max_jobs is None or executed < max_jobs or approve_without_execute)
        ):
            _approve(factory, cids[0])
            changed = True

        for job_id, job_type in _queued_jobs(factory, project_id):
            if max_jobs is not None and executed >= max_jobs:
                break
            if job_type.startswith("generate_") or job_type == "parse":
                if job_type == "parse":
                    if parse_entities is None:
                        continue
                    _fake_parse(factory, job_id, **parse_entities)
                else:
                    if fail_clip_seq is not None and job_type == "generate_clip":
                        db = factory()
                        try:
                            job = db.get(Job, job_id)
                            seq = None
                            if job.shot_id:
                                shot = db.get(Shot, job.shot_id)
                                seq = shot.seq if shot else None
                        finally:
                            db.close()
                        if seq == fail_clip_seq:
                            _fail_job(factory, job_id, f"镜头{seq}生成失败")
                            executed += 1
                            changed = True
                            continue
                    execute_generate_job(job_id)
                executed += 1
                changed = True
            elif job_type == "compose":
                _fake_compose(factory, job_id)
                executed += 1
                changed = True
            elif job_type == "export":
                _fake_export(factory, job_id)
                executed += 1
                changed = True
        if not changed:
            break
    return executed


def _goals(factory, session_id: str) -> list[dict]:
    db = factory()
    try:
        rows = db.scalars(
            select(AgentGoal)
            .where(AgentGoal.session_id == session_id)
            .order_by(AgentGoal.created_at)
        ).all()
        return [
            {
                "id": r.id,
                "status": r.status,
                "lifecycle": r.lifecycle_state,
                "project_id": r.project_id,
                "description": r.description,
                "fingerprint": r.fingerprint,
            }
            for r in rows
        ]
    finally:
        db.close()


def _latest_plan(factory, goal_id: str) -> dict | None:
    db = factory()
    try:
        plan = db.scalars(
            select(AgentPlan)
            .where(AgentPlan.goal_id == goal_id)
            .order_by(AgentPlan.revision.desc())
        ).first()
        if plan is None:
            return None
        steps = db.scalars(
            select(AgentPlanStep)
            .where(AgentPlanStep.plan_id == plan.id)
            .order_by(AgentPlanStep.step_index)
        ).all()
        return {
            "id": plan.id,
            "revision": plan.revision,
            "status": plan.status,
            "steps": [
                {
                    "id": s.id, "status": s.status, "tool_name": s.tool_name,
                    "job_id": s.job_id, "error_code": s.error_code,
                    "description": s.description, "args": s.args,
                }
                for s in steps
            ],
        }
    finally:
        db.close()


def _last_reply(factory, session_id: str) -> str:
    db = factory()
    try:
        msg = db.scalars(
            select(AgentMessage)
            .where(AgentMessage.session_id == session_id)
            .order_by(AgentMessage.created_at.desc())
        ).first()
        return msg.content if msg else ""
    finally:
        db.close()


# ── 场景 ──────────────────────────────────────────────────────────────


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
