"""RS5：剧本生成中阶段（STAGE_SCRIPT_GENERATING）不可答，仅「取消」有意义。

固定：
- 挂起登记中该阶段 answerable=False、expects 只接受 cancel；
- 生成中收到「可以」等答复不推进、不改状态，仍复述「正在生成」；
- 收到「取消」联动终止会话内异步剧本 Job、还原流程状态，之后可重新发起。
"""
from __future__ import annotations

import time

import pytest
from fastapi.testclient import TestClient


@pytest.fixture()
def client(tmp_path, monkeypatch):
    from sqlalchemy.orm import sessionmaker

    import app.core.database as db_mod
    from app.core.config import clear_settings_cache
    from app.main import app
    from app.models import Base

    engine = db_mod.make_engine(f'sqlite:///{tmp_path / "script_generating.db"}')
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


def _seed_project(db, name="小马过河") -> str:
    from app.models import Project
    from app.models.ids import project_id as new_project_id

    pid = new_project_id()
    db.add(Project(id=pid, name=name, aspect_ratio="9:16", status="draft"))
    db.commit()
    return pid


def _seed_session(db, *, project_id=None) -> str:
    from app.models import AgentSession
    from app.models.ids import agent_session_id

    sid = agent_session_id()
    db.add(
        AgentSession(
            id=sid,
            title="RS5-stage",
            project_id=project_id,
            status="active",
            workflow_state=None,
        )
    )
    db.commit()
    return sid


def _seed_generating_job(db, session_id, project_id):
    """播种一条生成中的 video_script Job（模拟已异步派发）。"""
    from app.models import AgentSession
    from app.services import video_workflow as vw
    from app.services.chat.turn import AsyncSpec, ChatTurn, TurnResult

    s = db.get(AgentSession, session_id)
    turn = ChatTurn(db, s, session_id, time.monotonic() + 60.0, content="生成小马过河的视频")
    spec = AsyncSpec(
        kind="chat.video_script",
        job_type="chat.video_script",
        session_id=session_id,
        project_id=project_id,
        task_def={
            "task_type": "video_script",
            "title": "生成剧本：小马过河",
            "stage_key": "script",
            "stage_name": "生成剧本",
            "message": "正在生成剧本",
        },
        job_params={"project_name": "小马过河"},
        payload={"route_action": "video_script_generating"},
    )
    result = TurnResult(
        reply="正在为你生成剧本…",
        payload={"route_action": "video_script_generating"},
        async_spec=spec,
    )
    msg = turn.commit(result)
    job_id = (msg.payload or {})["job_id"]

    vw.set_workflow_state(
        db,
        s,
        {
            "stage": vw.STAGE_SCRIPT_GENERATING,
            "project_id": project_id,
            "project_name": "小马过河",
        },
        commit=True,
    )
    return job_id


def test_pending_item_unanswerable_in_generating(db):
    from app.services import video_workflow as vw
    from app.services.chat.pending import pending_registry

    pid = _seed_project(db)
    sid = _seed_session(db, project_id=pid)
    _seed_generating_job(db, sid, pid)

    items = pending_registry.list(db, sid)
    vw_items = [i for i in items if i.kind == "video_workflow"]
    assert len(vw_items) == 1, items
    item = vw_items[0]
    assert item.answerable is False
    assert item.expects == ("cancel",)
    assert item.ref.get("stage") == vw.STAGE_SCRIPT_GENERATING


def test_generating_rejects_answer_then_cancel(db):
    from app.models import AgentSession, Job, Task
    from app.api.v1 import agent as A
    from app.services import video_workflow as vw
    from app.services.chat.async_steps import active_session_jobs

    pid = _seed_project(db)
    sid = _seed_session(db, project_id=pid)
    job_id = _seed_generating_job(db, sid, pid)
    s = db.get(AgentSession, sid)

    # 生成中回「可以」：不推进、状态不变
    reply, payload = A._handle_video_workflow(db, s, "可以", v2=True)
    assert payload and payload.get("workflow") == "script_generating", payload
    assert "正在生成" in reply
    db.expire_all()
    s = db.get(AgentSession, sid)
    assert vw.get_workflow_state(s).get("stage") == vw.STAGE_SCRIPT_GENERATING

    # 回「取消」：终止异步 Job、还原流程状态
    reply, payload = A._handle_video_workflow(db, s, "取消", v2=True)
    assert payload and payload.get("workflow") == "cancelled", payload
    assert payload.get("former_stage") == vw.STAGE_SCRIPT_GENERATING
    db.commit()

    db.expire_all()
    job = db.get(Job, job_id)
    assert job.status == "cancelled"
    task_id = (job.params or {}).get("task_id")
    assert db.get(Task, task_id).status == "cancelled"
    s = db.get(AgentSession, sid)
    state = vw.get_workflow_state(s)
    # 清空流程后 stage 不再保留（set_workflow_state 会补写 _updated_at 时间戳）
    assert state.get("stage") in (None, vw.STAGE_IDLE), state
    assert active_session_jobs(db, sid) == []

    # 取消后可重新发起（回到 idle，裸剧本请求给出友好询问）
    reply2, payload2 = A._handle_video_workflow(db, s, "帮我生成剧本", v2=True)
    assert payload2 and payload2.get("workflow") == "ask_story_name", payload2
