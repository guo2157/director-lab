"""RS5：超预算慢步骤异步化 —— 声明→提交→执行→写回→取消→重启对账。

覆盖四类 chat job 的端到端闭环，不触真实网络 / LLM：
- 同步预算内即返回任务卡（Job queued + Task running + Stage running + 消息 payload 带
  job_id / async_job_type / reply_to / task_card）；
- 执行器写回（video 剧本确认卡、revise 修改稿、music 结算、runtime tick 跳过结算）；
- 取消联动（cancel_session_jobs → Job/Task 取消、视频阶段还原，之后执行器不再出卡）；
- worker 重启对账（残留 running → failed + 说明消息 + 视频阶段还原）。
"""
from __future__ import annotations

import time

import pytest
from fastapi.testclient import TestClient


# ---------------------------------------------------------------------------
# 夹具：临时 SQLite + TestClient（范式同 test_chat_music_lyrics_cancel.py）
# ---------------------------------------------------------------------------


@pytest.fixture()
def client(tmp_path, monkeypatch):
    from sqlalchemy.orm import sessionmaker

    import app.core.database as db_mod
    from app.core.config import clear_settings_cache
    from app.main import app
    from app.models import Base

    engine = db_mod.make_engine(f'sqlite:///{tmp_path / "chat_async.db"}')
    Base.metadata.create_all(engine)
    monkeypatch.setattr(db_mod, "engine", engine)
    monkeypatch.setattr(
        db_mod,
        "SessionLocal",
        sessionmaker(bind=engine, autoflush=False, expire_on_commit=False),
    )
    clear_settings_cache()
    yield TestClient(app)
    clear_settings_cache()


@pytest.fixture()
def db(client):
    import app.core.database as db_mod

    session = db_mod.SessionLocal()
    yield session
    session.close()


# ---------------------------------------------------------------------------
# 播种工具
# ---------------------------------------------------------------------------


def _seed_project(db, name="测试项目") -> str:
    from app.models import Project
    from app.models.ids import project_id as new_project_id

    pid = new_project_id()
    db.add(Project(id=pid, name=name, aspect_ratio="9:16", status="draft"))
    db.commit()
    return pid


def _seed_session(db, *, project_id=None, title="RS5") -> str:
    from app.models import AgentSession
    from app.models.ids import agent_session_id

    sid = agent_session_id()
    db.add(
        AgentSession(
            id=sid,
            title=title,
            project_id=project_id,
            status="active",
            workflow_state=None,
        )
    )
    db.commit()
    return sid


def _seed_user_message(db, session_id, content="生成视频") -> str:
    from app.services.chat.messages import append_session_message

    msg = append_session_message(db, session_id, role="user", content=content, payload={})
    db.commit()
    return msg.id


def _set_generating(db, session_id, project_id, *, script_draft=None, project_name="小马过河"):
    from app.models import AgentSession
    from app.services import video_workflow as vw

    s = db.get(AgentSession, session_id)
    state = {
        "stage": vw.STAGE_SCRIPT_GENERATING,
        "project_id": project_id,
        "project_name": project_name,
    }
    if script_draft is not None:
        state["script_draft"] = script_draft
    vw.set_workflow_state(db, s, state, commit=True)
    return s


def _declare_async_job(
    db,
    session_id,
    project_id,
    *,
    kind,
    job_type,
    reply_to=None,
    job_params=None,
    task_def=None,
    link_task=False,
    content="生成视频",
    reply="正在处理…",
    route_action="video_script_generating",
):
    """走 ChatTurn 声明 → commit，模拟同步预算内返回任务卡。"""
    from app.models import AgentSession
    from app.services.chat.turn import AsyncSpec, ChatTurn, TurnResult

    s = db.get(AgentSession, session_id)
    turn = ChatTurn(db, s, session_id, time.monotonic() + 60.0, content=content)
    spec = AsyncSpec(
        kind=kind,
        job_type=job_type,
        session_id=session_id,
        project_id=project_id,
        link_task=link_task,
        task_def=task_def
        or {
            "task_type": job_type,
            "title": "异步任务",
            "stage_key": "main",
            "stage_name": "执行",
            "message": "任务执行中",
        },
        job_params=job_params or {},
        payload={"route_action": route_action},
    )
    result = TurnResult(
        reply=reply,
        payload={"route_action": route_action},
        async_spec=spec,
        reply_to=reply_to,
    )
    msg = turn.commit(result)
    return msg


def _last_assistant(db, session_id):
    from app.models import AgentMessage

    return (
        db.query(AgentMessage)
        .filter(AgentMessage.session_id == session_id, AgentMessage.role == "assistant")
        .order_by(AgentMessage.seq.desc())
        .first()
    )


# ---------------------------------------------------------------------------
# 1) 同步任务卡 + video_script 写回
# ---------------------------------------------------------------------------


def test_sync_task_card_then_video_script_writeback(db, monkeypatch):
    from app.models import Job, Task, TaskStage
    from app.services import video_workflow as vw
    from app.worker import chat_async_executor as ex

    pid = _seed_project(db)
    sid = _seed_session(db, project_id=pid)
    user_id = _seed_user_message(db, sid)

    msg = _declare_async_job(
        db,
        sid,
        pid,
        kind="chat.video_script",
        job_type="chat.video_script",
        reply_to=user_id,
        job_params={"project_name": "小马过河", "style": "动画", "orientation": "9:16"},
        task_def={
            "task_type": "video_script",
            "title": "生成剧本：小马过河",
            "stage_key": "script",
            "stage_name": "生成剧本",
            "message": "正在生成剧本",
        },
        reply="正在为你生成剧本，完成后会给你确认卡。",
    )

    # —— 同步返回：消息 payload 带任务卡 + job 元信息 ——
    payload = msg.payload or {}
    job_id = payload.get("job_id")
    assert job_id, payload
    assert payload.get("async_job_type") == "chat.video_script"
    assert payload.get("reply_to") == user_id
    task_card = payload.get("task_card")
    assert task_card and task_card.get("task_id") == payload.get("task_id")

    db.expire_all()
    job = db.get(Job, job_id)
    assert job is not None and job.status == "queued"
    task_id = (job.params or {}).get("task_id")
    assert task_id
    task = db.get(Task, task_id)
    assert task is not None and task.status == "running"
    stage = db.query(TaskStage).filter(TaskStage.job_id == job_id).one()
    assert stage.status == "running"

    # —— 执行器写回确认卡 ——
    _set_generating(db, sid, pid)
    monkeypatch.setattr(
        vw, "search_web_materials", lambda *a, **k: (["素材段落"], ["https://e/a"])
    )
    monkeypatch.setattr(
        vw, "generate_script_from_materials", lambda *a, **k: "第一版剧本草稿"
    )

    res = ex.execute_chat_job(job_id, "chat.video_script")
    assert res.get("ok") is True, res
    assert res.get("workflow") == "script_draft"

    db.expire_all()
    job = db.get(Job, job_id)
    assert job.status == "succeeded"
    assert job.result and job.result.get("workflow") == "script_draft"

    from app.models import AgentSession

    s = db.get(AgentSession, sid)
    state = vw.get_workflow_state(s)
    assert state.get("stage") == vw.STAGE_SCRIPT_DRAFT
    assert state.get("script_draft") == "第一版剧本草稿"

    out = _last_assistant(db, sid)
    op = out.payload or {}
    assert op.get("route_action") == "video_workflow"
    assert op.get("workflow") == "script_draft"
    assert op.get("confirmation"), op  # 确认卡（项目存在时应非空）
    assert op.get("reply_to") == user_id
    assert op.get("sources") == ["https://e/a"]

    task = db.get(Task, task_id)
    assert task.status == "completed"


# ---------------------------------------------------------------------------
# 2) video_script_revise 写回
# ---------------------------------------------------------------------------


def test_video_script_revise_writeback(db, monkeypatch):
    from app.models import Job
    from app.services import video_workflow as vw
    from app.worker import chat_async_executor as ex

    pid = _seed_project(db)
    sid = _seed_session(db, project_id=pid)
    user_id = _seed_user_message(db, sid, content="把结局改得温暖一点")

    msg = _declare_async_job(
        db,
        sid,
        pid,
        kind="chat.video_script_revise",
        job_type="chat.video_script_revise",
        reply_to=user_id,
        job_params={"project_name": "小马过河", "feedback": "结局温暖一点"},
        reply="正在按你的建议修改剧本…",
        route_action="video_script_revising",
    )
    job_id = (msg.payload or {})["job_id"]

    # revise 执行要求 stage 仍为 generating（旧稿由 state 回读）
    _set_generating(db, sid, pid, script_draft="旧版剧本")
    monkeypatch.setattr(vw, "revise_script", lambda *a, **k: "修改后剧本")

    res = ex.execute_chat_job(job_id, "chat.video_script_revise")
    assert res.get("ok") is True, res
    assert res.get("workflow") == "script_revised"

    db.expire_all()
    job = db.get(Job, job_id)
    assert job.status == "succeeded"

    from app.models import AgentSession

    s = db.get(AgentSession, sid)
    state = vw.get_workflow_state(s)
    assert state.get("script_draft") == "修改后剧本"
    assert int(state.get("revision_count") or 0) == 1

    out = _last_assistant(db, sid)
    assert (out.payload or {}).get("workflow") == "script_revised"


# ---------------------------------------------------------------------------
# 3) 取消联动：Job/Task 取消、状态还原、执行器不再出卡
# ---------------------------------------------------------------------------


def test_cancel_jobs_and_restore_state(db):
    from app.models import AgentSession, Job, Task
    from app.services import video_workflow as vw
    from app.services.chat.async_steps import (
        VIDEO_SCRIPT_JOB_TYPES,
        cancel_session_jobs,
    )
    from app.worker import chat_async_executor as ex

    pid = _seed_project(db)
    sid = _seed_session(db, project_id=pid)
    user_id = _seed_user_message(db, sid)

    msg = _declare_async_job(
        db,
        sid,
        pid,
        kind="chat.video_script",
        job_type="chat.video_script",
        reply_to=user_id,
        job_params={"project_name": "小马过河"},
        reply="正在生成剧本…",
    )
    job_id = (msg.payload or {})["job_id"]
    _set_generating(db, sid, pid)

    cancelled = cancel_session_jobs(db, sid, kinds=VIDEO_SCRIPT_JOB_TYPES)
    assert cancelled == 1
    # 生产链路由 chat() 统一提交；此处显式提交释放写锁，供执行器独立 Session 读取
    db.commit()

    db.expire_all()
    job = db.get(Job, job_id)
    assert job.status == "cancelled"
    assert job.error_code == "cancelled"
    task_id = (job.params or {}).get("task_id")
    assert db.get(Task, task_id).status == "cancelled"

    s = db.get(AgentSession, sid)
    assert vw.get_workflow_state(s).get("stage") == vw.STAGE_IDLE

    # 已取消的 Job 不再被 worker 拾取、不出确认卡
    res = ex.execute_chat_job(job_id, "chat.video_script")
    assert res.get("ok") is False
    assert res.get("reason") == "not_queued"
    db.expire_all()
    out = _last_assistant(db, sid)
    assert (out.payload or {}).get("route_action") != "video_workflow"


# ---------------------------------------------------------------------------
# 4) worker 重启对账：残留 running → failed + 说明消息 + 阶段还原
# ---------------------------------------------------------------------------


def test_restart_reconcile_marks_failed(db):
    from app.models import AgentSession, Job, Task
    from app.services import task_orchestrator as orch
    from app.services import video_workflow as vw

    pid = _seed_project(db)
    sid = _seed_session(db, project_id=pid)
    user_id = _seed_user_message(db, sid)

    msg = _declare_async_job(
        db,
        sid,
        pid,
        kind="chat.video_script",
        job_type="chat.video_script",
        reply_to=user_id,
        job_params={"project_name": "小马过河"},
        reply="正在生成剧本…",
    )
    job_id = (msg.payload or {})["job_id"]
    # 模拟 worker 已接手（running）后进程重启
    _set_generating(db, sid, pid)
    job = db.get(Job, job_id)
    job.status = "running"
    db.commit()

    closed = orch.reconcile_orphan_tasks(db)
    assert closed >= 1

    db.expire_all()
    job = db.get(Job, job_id)
    assert job.status == "failed"
    assert job.error_code == "worker_restarted"

    task_id = (job.params or {}).get("task_id")
    assert db.get(Task, task_id).status == "failed"

    # 无草稿 → 还原为 idle
    s = db.get(AgentSession, sid)
    assert vw.get_workflow_state(s).get("stage") == vw.STAGE_IDLE

    out = _last_assistant(db, sid)
    op = out.payload or {}
    assert op.get("route_action") == "async_interrupted"
    assert op.get("job_id") == job_id
    assert op.get("error_code") == "worker_restarted"


# ---------------------------------------------------------------------------
# 5) music_lyrics：执行器复用写歌词并结算 Job
# ---------------------------------------------------------------------------


def test_music_lyrics_job_settles(db, monkeypatch):
    from app.models import Job, Task
    from app.services.chat import music_handler
    from app.worker import chat_async_executor as ex

    pid = _seed_project(db)
    sid = _seed_session(db, project_id=pid)

    msg = _declare_async_job(
        db,
        sid,
        pid,
        kind="chat.music_lyrics",
        job_type="chat.music_lyrics",
        job_params={"topic": "夏天的海"},
        task_def={
            "task_type": "music_lyrics",
            "title": "写歌词：夏天的海",
            "stage_key": "lyrics",
            "stage_name": "创作歌词",
            "message": "正在创作歌词",
        },
        reply="正在创作歌词…",
        route_action="music_lyrics_writing",
    )
    job_id = (msg.payload or {})["job_id"]

    import app.core.database as db_mod

    def _fake_run_lyrics(task_id, session_id, brief, reply_to=None, job_id=None):
        d = db_mod.SessionLocal()
        try:
            t = d.get(Task, task_id)
            t.status = "completed"
            d.commit()
        finally:
            d.close()

    monkeypatch.setattr(music_handler, "_run_lyrics_job", _fake_run_lyrics)

    res = ex.execute_chat_job(job_id, "chat.music_lyrics")
    assert res.get("ok") is True, res

    db.expire_all()
    job = db.get(Job, job_id)
    assert job.status == "succeeded"
    assert job.result and job.result.get("task_id")


# ---------------------------------------------------------------------------
# 6) runtime_tick：目标无需推进时跳过并结算 Job
# ---------------------------------------------------------------------------


def test_runtime_tick_skipped_settles(db, monkeypatch):
    from app.api.v1 import agent as A
    from app.models import Job, Task
    from app.worker import chat_async_executor as ex

    pid = _seed_project(db)
    sid = _seed_session(db, project_id=pid)

    msg = _declare_async_job(
        db,
        sid,
        pid,
        kind="chat.runtime_tick",
        job_type="chat.runtime_tick",
        job_params={"mode": "continue", "goal_id": "gol_test"},
        task_def={
            "task_type": "runtime_tick",
            "title": "推进目标",
            "stage_key": "tick",
            "stage_name": "推进",
            "message": "正在推进目标",
        },
        reply="正在推进当前目标…",
        route_action="agent_runtime",
    )
    job_id = (msg.payload or {})["job_id"]

    monkeypatch.setattr(A, "_chat_runtime_tick", lambda *a, **k: None)

    res = ex.execute_chat_job(job_id, "chat.runtime_tick")
    assert res.get("ok") is True, res
    assert res.get("skipped") is True

    db.expire_all()
    job = db.get(Job, job_id)
    assert job.status == "succeeded"
    assert job.result and job.result.get("skipped") is True
    task_id = (job.params or {}).get("task_id")
    assert db.get(Task, task_id).status == "completed"
