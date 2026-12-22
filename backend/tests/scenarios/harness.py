"""Phase F9 场景测试共用 harness。

把 Phase B10 / C9 / D9 中重复的环境搭建、种子构造、Worker 单轮驱动、
审批与审核快捷函数集中到这里；各阶段 E2E 改为从本模块导入，保留原测试
函数与行为不变。

约定：
- ``_MEDIA`` 为模块级当前 tmp media 目录，由 ``_media_dir()`` 读取；
- 保留 Phase B/C/D 原先使用的带下划线函数名（``_session`` / ``_seed`` /
  ``_spec`` / ``_run_goal`` / ``_drive`` / ``_goals`` / ``_latest_plan`` /
  ``_last_reply`` / ``_job_types`` / ``_queued_jobs`` / ``_run_jobs`` /
  ``_fail_job`` / ``_pending_confirmations`` / ``_approve`` / ``_fake_*`` /
  ``_asset_job_count`` / ``_seed_project`` / ``_install_settings`` 等），
  同时提供去下划线的别名；D9 用到的 ``_all_steps`` / ``_latest_steps`` /
  ``_assets`` / ``_reviewable_assets`` / ``_approve_via_api`` /
  ``_set_policy`` 也一并迁入。
"""

from __future__ import annotations

import hashlib
from datetime import datetime

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import sessionmaker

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
from app.services import agent_runtime, approvals
from app.services.agent_resume import process_marked, sweep
from app.services.goal_spec import GoalBudgetSpec, GoalScope, GoalSpec

_MEDIA = None


def _media_dir():
    return _MEDIA


def _install_settings(monkeypatch, settings, tmp_path):
    """把 Settings 装进 app.core.config 的进程内缓存。

    多数模块在顶部 `from app.core.config import get_settings`，只 patch
    app.core.config.get_settings 无法影响它们已绑定的引用；直接写缓存并让
    runtime_settings 路径指向不存在的文件，所有调用方都会拿到同一份配置。
    """
    import app.core.config as config_mod

    missing = tmp_path / "no_runtime_settings.json"
    monkeypatch.setattr(config_mod, "_runtime_settings_path", lambda: missing)
    monkeypatch.setattr(config_mod, "_settings_cache", settings)
    monkeypatch.setattr(config_mod, "_runtime_settings_mtime", None)


@pytest.fixture()
def env(tmp_path, monkeypatch):
    """tmp 库 + tmp media + render_mock + 开关打开。"""
    import app.core.database as db_mod
    from app.core.config import Settings, clear_settings_cache
    from app.main import app
    from app.models import Base

    global _MEDIA
    _MEDIA = tmp_path / "media"
    _MEDIA.mkdir(parents=True, exist_ok=True)

    engine = db_mod.make_engine(f"sqlite:///{tmp_path / 'e2e.db'}")
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    monkeypatch.setattr(db_mod, "engine", engine)
    monkeypatch.setattr(db_mod, "SessionLocal", factory)

    settings = Settings(
        render_mock=True,
        media_dir=_MEDIA,
        data_dir=tmp_path / "data",
        agent_runtime_chat_enabled=True,
    )
    _install_settings(monkeypatch, settings, tmp_path)

    # 意图识别与主对话 LLM 打桩（不连真实 LLM）
    import app.services.intent_router as ir_mod
    from app.services.intent_router import IntentResult

    def _classify(content, **kwargs):
        if "生成" in content or "分镜图" in content:
            return IntentResult(
                "generate_request", "测试桩：批量生成", goal="批量生成",
                subcategory="asset.generate", risk_level="medium",
                confidence=1.0, source="test_stub",
            )
        return IntentResult("query", "测试桩：普通对话", risk_level="low",
                            confidence=1.0, source="test_stub")

    monkeypatch.setattr(ir_mod, "classify_intent", _classify)
    import app.api.v1.agent as agent_mod

    monkeypatch.setattr(agent_mod.LLMClient, "chat_messages", lambda self, m, **k: "普通回复")

    client = TestClient(app)
    yield {"client": client, "factory": factory, "tmp_path": tmp_path, "settings": settings}
    clear_settings_cache()


# ── 会话 ──────────────────────────────────────────────────────────────


def _session(client, project_id, title="E2E"):
    r = client.post("/api/agent/sessions", json={"title": title, "project_id": project_id})
    assert r.status_code == 201, r.text
    return r.json()["id"]


def _chat(client, session_id: str, content: str) -> dict:
    response = client.post(
        f"/api/agent/sessions/{session_id}/chat", json={"content": content}
    )
    assert response.status_code == 200, response.text
    return response.json()


# ── Phase B 精简种子 ───────────────────────────────────────────────────


def _seed_project(factory, *, characters=3, with_assets=0):
    """已解析项目 + N 个角色（可带真实定妆图）+ 场景基准图 + 镜头 + 图像工作流。"""
    db = factory()
    now = datetime.now()
    media = _media_dir()
    try:
        project = Project(
            id=ids.project_id(), name="E2E 项目", aspect_ratio="9:16",
            creation_type="script", status="active", created_at=now, updated_at=now,
        )
        db.add(project)
        db.flush()
        script = ScriptVersion(
            id=ids.script_version_id(), project_id=project.id, version=1,
            content_snapshot="E2E 剧本内容", content_hash="hash-v1", created_at=now,
        )
        db.add(script)
        db.flush()
        project.current_script_version_id = script.id
        pv = ParseVersion(
            id=ids.parse_version_id(), project_id=project.id,
            script_version_id=script.id, version=1, status="current", created_at=now,
        )
        db.add(pv)
        db.flush()
        project.current_parse_version_id = pv.id
        h = hashlib.sha256(script.content_snapshot.encode("utf-8")).hexdigest()
        script.content_hash = h
        project.estimated_text_hash = h

        scene = Scene(id=ids.scene_id(), project_id=project.id, episode=1, seq=1, title="场景一")
        db.add(scene)
        db.flush()
        db.add(
            Shot(id=ids.shot_id(), scene_id=scene.id, episode=1, seq=1,
                 shot_kind="normal", duration=3)
        )
        base_name = "e2e_baseline.png"
        (media / base_name).write_bytes(b"x")
        baseline = Asset(
            id=ids.asset_id(), project_id=project.id, asset_type="scene",
            name="场景一基准图", version=1, file_path=base_name, validity="current",
        )
        db.add(baseline)
        db.flush()
        scene.baseline_asset_id = baseline.id

        for idx in range(characters):
            c = Character(id=ids.character_id(), project_id=project.id, name=f"角色{idx + 1}")
            db.add(c)
            db.flush()
            if idx < with_assets:
                name = f"e2e_char_{idx + 1}.png"
                (media / name).write_bytes(b"x")
                asset = Asset(
                    id=ids.asset_id(), project_id=project.id, asset_type="character",
                    name=f"角色{idx + 1}定妆图", version=1, file_path=name, validity="current",
                )
                db.add(asset)
                db.flush()
                c.portrait_asset_id = asset.id

        # mock 图像工作流（SaveImage 带 $output.cover 标记）
        definition = {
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
        }
        db.add(
            Workflow(
                id=ids.workflow_id(), name="E2E 图像工作流", workflow_type="image",
                is_default=True, is_builtin=True, version=1, definition=definition,
            )
        )
        db.add(Job(id=ids.job_id(), project_id=project.id, job_type="parse",
                   status="succeeded", created_at=now))
        db.commit()
        return project.id
    finally:
        db.close()


def _run_jobs(factory, project_id):
    """直接执行项目下所有 queued 生成任务（单测环境无 worker 进程）。"""
    from app.worker.executor import execute_generate_job

    db = factory()
    try:
        job_ids = [
            j.id
            for j in db.scalars(
                select(Job).where(
                    Job.project_id == project_id, Job.status == "queued"
                )
            ).all()
            if j.job_type.startswith("generate_")
        ]
    finally:
        db.close()
    results = [execute_generate_job(jid) for jid in job_ids]
    return job_ids, results


def _steps(factory, plan_id):
    db = factory()
    try:
        return [
            {
                "id": s.id, "status": s.status, "tool_name": s.tool_name,
                "job_id": s.job_id, "confirmation_id": s.confirmation_id,
                "error_code": s.error_code, "step_key": s.step_key,
            }
            for s in db.scalars(
                select(AgentPlanStep)
                .where(AgentPlanStep.plan_id == plan_id)
                .order_by(AgentPlanStep.step_index)
            ).all()
        ]
    finally:
        db.close()


def _goal_payload(client, session_id):
    r = client.get(f"/api/agent/{session_id}/goal")
    assert r.status_code == 200, r.text
    return r.json()


def _db_goal(factory, goal_id):
    db = factory()
    try:
        row = db.get(AgentGoal, goal_id)
        plan = db.scalars(
            select(AgentPlan).where(AgentPlan.goal_id == goal_id).order_by(AgentPlan.revision.desc())
        ).first()
        return {
            "status": row.status,
            "lifecycle_state": row.lifecycle_state,
            "task_id": row.task_id,
            "agent_task_id": row.agent_task_id,
            "plan_id": plan.id if plan else None,
            "plan_status": plan.status if plan else None,
        }
    finally:
        db.close()


# ── Phase C 种子与驱动 ─────────────────────────────────────────────────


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
    script_content: str | None = None,
    character_descriptions: dict | None = None,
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
                content_snapshot=script_content or "第一场 日 内 客厅\n角色A：你好。",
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
                    id=ids.character_id(), project_id=project.id, name=f"角色{idx + 1}",
                    description=(character_descriptions or {}).get(idx),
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
    """公共资产生成 Job 数（job_type=generate_keyframe 且无 shot_id）。"""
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


def _shot_keyframe_job_count(factory, project_id: str) -> int:
    """镜头分镜图 Job 数（generate_keyframe 且 shot_id 非空）。"""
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
        for idx in range(shots):
            db.add(
                Shot(
                    id=ids.shot_id(), scene_id=scene.id, episode=1, seq=idx + 1,
                    shot_kind="normal", duration=3,
                )
            )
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


# ── 审核 / 策略（原 Phase D runtime 工具） ─────────────────────────────


def _set_policy(factory, project_id: str, *, asset_review=False, keyframe_review=False) -> None:
    db = factory()
    try:
        project = db.get(Project, project_id)
        settings = dict(project.settings or {})
        settings["review_policy"] = {
            "asset_review": asset_review,
            "keyframe_review": keyframe_review,
        }
        project.settings = settings
        db.commit()
    finally:
        db.close()


def _clear_policy(factory, project_id: str) -> None:
    db = factory()
    try:
        project = db.get(Project, project_id)
        settings = dict(project.settings or {})
        settings.pop("review_policy", None)
        project.settings = settings or None
        db.commit()
    finally:
        db.close()


def _assets(factory, project_id: str, asset_type: str | None = None) -> list[dict]:
    db = factory()
    try:
        query = select(Asset).where(Asset.project_id == project_id)
        if asset_type:
            query = query.where(Asset.asset_type == asset_type)
        return [
            {
                "id": a.id,
                "asset_type": a.asset_type,
                "name": a.name,
                "version": a.version,
                "validity": a.validity,
                "review_status": a.review_status,
                "review_round": a.review_round,
            }
            for a in db.scalars(query.order_by(Asset.version)).all()
        ]
    finally:
        db.close()


def _reviewable_assets(factory, project_id: str) -> list[dict]:
    """参与审核的当前资产（角色 / 场景 / 道具 / 分镜图）。"""
    return [
        a
        for a in _assets(factory, project_id)
        if a["asset_type"] in ("character", "scene", "prop", "keyframe")
        and a["validity"] == "current"
    ]


def _approve_via_api(client, project_id: str, asset: dict) -> None:
    response = client.post(
        f"/api/projects/{project_id}/assets/{asset['id']}/review",
        json={"action": "approve", "expected_version": asset["version"]},
    )
    assert response.status_code == 200, response.text


def _latest_steps(factory, goal_id: str) -> list[dict]:
    db = factory()
    try:
        plan = db.scalars(
            select(AgentPlan)
            .where(AgentPlan.goal_id == goal_id)
            .order_by(AgentPlan.revision.desc())
        ).first()
        if plan is None:
            return []
        rows = db.scalars(
            select(AgentPlanStep)
            .where(AgentPlanStep.plan_id == plan.id)
            .order_by(AgentPlanStep.step_index)
        ).all()
        return [
            {
                "key": s.step_key,
                "type": s.step_type,
                "tool": s.tool_name,
                "status": s.status,
                "args": s.args,
                "error_code": s.error_code,
            }
            for s in rows
        ]
    finally:
        db.close()


def _all_steps(factory, goal_id: str) -> list[dict]:
    """该 Goal 所有 revision 的步骤（跨 revision 检查终态）。"""
    db = factory()
    try:
        plan_ids = list(
            db.scalars(select(AgentPlan.id).where(AgentPlan.goal_id == goal_id)).all()
        )
        if not plan_ids:
            return []
        rows = db.scalars(
            select(AgentPlanStep)
            .where(AgentPlanStep.plan_id.in_(plan_ids))
            .order_by(AgentPlanStep.step_index)
        ).all()
        return [
            {
                "key": s.step_key,
                "type": s.step_type,
                "tool": s.tool_name,
                "status": s.status,
                "args": s.args,
                "error_code": s.error_code,
            }
            for s in rows
        ]
    finally:
        db.close()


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


__all__ = [
    "_MEDIA",
    "_all_steps",
    "_approve",
    "_approve_via_api",
    "_asset_job_count",
    "_assets",
    "_chat",
    "_clear_policy",
    "_db_goal",
    "_drive",
    "_fail_job",
    "_fake_compose",
    "_fake_export",
    "_fake_parse",
    "_goal_payload",
    "_goals",
    "_install_settings",
    "_job_types",
    "_last_assistant",
    "_last_reply",
    "_latest_plan",
    "_latest_steps",
    "_media_dir",
    "_pending_confirmations",
    "_queued_jobs",
    "_reviewable_assets",
    "_run_goal",
    "_run_jobs",
    "_seed",
    "_seed_project",
    "_session",
    "_set_policy",
    "_shot_keyframe_job_count",
    "_shots",
    "_spec",
    "_steps",
    "env",
    "process_marked",
    "sweep",
]
