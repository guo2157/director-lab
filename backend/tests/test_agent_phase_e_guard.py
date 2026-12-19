"""Phase E：自动放行执行失败补偿 + 镜头级在途去重。"""
from datetime import datetime

import pytest
from sqlalchemy.orm import sessionmaker

from app.core.database import make_engine
from app.models import (
    AgentConfirmation,
    AgentMessage,
    AgentSession,
    AgentTask,
    Base,
    Job,
    Project,
    Scene,
    Shot,
    ids,
)


@pytest.fixture()
def db(tmp_path):
    engine = make_engine(f"sqlite:///{tmp_path / 'phase_e.db'}")
    Base.metadata.create_all(engine)
    session = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)()
    now = datetime.now()
    project = Project(
        id=ids.project_id(),
        name="Phase E 项目",
        aspect_ratio="9:16",
        creation_type="script",
        status="active",
        created_at=now,
        updated_at=now,
    )
    session.add(project)
    session.flush()
    scene = Scene(
        id=ids.scene_id(),
        project_id=project.id,
        episode=1,
        seq=1,
        title="测试场景",
        created_at=now,
        updated_at=now,
    )
    session.add(scene)
    session.flush()
    shot = Shot(
        id=ids.shot_id(),
        scene_id=scene.id,
        episode=1,
        seq=1,
        shot_kind="normal",
        duration=3,
    )
    session.add(shot)
    agent_session = AgentSession(
        id="ags_phase_e_test", title="Phase E 测试会话", status="active", project_id=project.id
    )
    session.add(agent_session)
    session.commit()
    yield session, project, scene, shot, agent_session
    session.close()


def _failed_result(code="keyframe_not_ready", message="分镜图尚未就绪"):
    from app.services.agent_tool_impls import ToolResult

    return ToolResult(ok=False, error_code=code, error_message=message)


def test_approve_generate_failure_marks_execution_failed(db, monkeypatch):
    """Q8：_approve_and_run_generate 执行失败后审批记录不得停留在 approved。"""
    from app.api.v1.agent import _approve_and_run_generate
    from app.services import agent_tools, approvals

    session, project, _scene, shot, agent_session = db
    conf = approvals.create_confirmation(
        session,
        session_id=agent_session.id,
        tool_name="run_generate",
        args={
            "project_id": project.id,
            "shot_id": shot.id,
            "target": "keyframe",
            "workflow_id": "wf_deadbeef",
        },
        goal="生成镜头分镜图",
    )
    captured = {}

    def fake_execute(db_, name, *, approved=False, **kwargs):
        captured.update({"name": name, "approved": approved, **kwargs})
        return _failed_result()

    monkeypatch.setattr(agent_tools, "execute_tool", fake_execute)
    result = _approve_and_run_generate(session, conf.id, "对话即授权测试")

    assert result.ok is False
    assert captured["name"] == "run_generate" and captured["approved"] is True
    session.expire_all()
    refreshed = session.get(AgentConfirmation, conf.id)
    assert refreshed.status == "execution_failed"
    task = session.get(AgentTask, refreshed.task_id)
    assert task is not None and task.status == "failed"
    assert "分镜图尚未就绪" in (task.result_summary or "")
    # 审批面板不再展示失败记录
    assert all(c.id != conf.id for c in approvals.list_pending(session, agent_session.id))
    # 审计消息记录执行失败原因
    msgs = (
        session.query(AgentMessage)
        .filter(AgentMessage.session_id == agent_session.id, AgentMessage.role == "approval")
        .all()
    )
    failed_msgs = [m for m in msgs if (m.payload or {}).get("action") == "execution_failed"]
    assert len(failed_msgs) == 1
    assert failed_msgs[0].payload["confirmation_id"] == conf.id
    assert "分镜图尚未就绪" in failed_msgs[0].payload["error_message"]
    # 幂等：对已补偿记录再次调用不改写状态
    again = approvals.mark_task_execution_failed(session, conf.id, "再次失败")
    assert again.status == "execution_failed"
    # 用户说「重试」：同入参重新建一条新的 pending 申请（不复用失败记录）
    retry = approvals.create_confirmation(
        session,
        session_id=agent_session.id,
        tool_name="run_generate",
        args={
            "project_id": project.id,
            "shot_id": shot.id,
            "target": "keyframe",
            "workflow_id": "wf_deadbeef",
        },
        goal="生成镜头分镜图",
    )
    assert retry.id != conf.id and retry.status == "pending"


def test_approve_voice_failure_marks_execution_failed(db, monkeypatch):
    """Q8：_approve_and_run_voice 执行失败同样补偿为 execution_failed。"""
    from app.api.v1.agent import _approve_and_run_voice
    from app.services import agent_tools, approvals

    session, _project, _scene, _shot, agent_session = db
    conf = approvals.create_confirmation(
        session,
        session_id=agent_session.id,
        tool_name="run_voice_clone",
        args={"character_id": "chr_deadbeef", "reference_asset_id": "ast_deadbeef"},
        goal="克隆角色音色",
    )

    monkeypatch.setattr(
        agent_tools,
        "execute_tool",
        lambda db_, name, *, approved=False, **kwargs: _failed_result(
            "voice_invalid", "参考音频无效"
        ),
    )
    result = _approve_and_run_voice(
        session, conf.id, "对话指令即授权测试", tool_name="run_voice_clone"
    )

    assert result.ok is False
    session.expire_all()
    refreshed = session.get(AgentConfirmation, conf.id)
    assert refreshed.status == "execution_failed"
    task = session.get(AgentTask, refreshed.task_id)
    assert task is not None and task.status == "failed"
    assert "参考音频无效" in (task.result_summary or "")


def test_mark_task_execution_failed_only_touches_approved(db):
    """补偿只处理 approved，不改写已拒绝等终态记录。"""
    from app.services import approvals

    session, _project, _scene, _shot, agent_session = db
    conf = approvals.create_confirmation(
        session,
        session_id=agent_session.id,
        tool_name="run_generate",
        args={"project_id": "prj_x", "shot_id": "sht_x", "target": "keyframe"},
        goal="将被拒绝的申请",
    )
    approvals.resolve_confirmation(session, confirmation_id=conf.id, approve=False, comment="拒绝")
    approvals.mark_task_execution_failed(session, conf.id, "不应覆盖")
    session.expire_all()
    assert session.get(AgentConfirmation, conf.id).status == "rejected"


def test_inflight_shot_job_single_and_batch_dedupe(db):
    """Q9：镜头级在途任务命中时直接复用，不重复创建审批记录。"""
    from app.api.v1.agent import (
        _inflight_shot_job,
        _try_batch_generate_shots,
        _try_create_generate_approval,
    )

    session, project, _scene, shot, agent_session = db
    job = Job(
        id=ids.job_id(),
        project_id=project.id,
        shot_id=shot.id,
        job_type="generate_keyframe",
        status="queued",
        created_at=datetime.now(),
    )
    session.add(job)
    session.commit()

    assert _inflight_shot_job(session, shot.id, "generate_keyframe").id == job.id
    assert _inflight_shot_job(session, shot.id, "generate_clip") is None

    reply, payload = _try_create_generate_approval(
        session, agent_session, agent_session.id, "生成第 1 镜的分镜图"
    )
    assert payload and payload.get("inflight") is True
    assert payload.get("job_id") == job.id
    assert "正在生成中" in reply
    assert session.query(AgentConfirmation).count() == 0

    reply_batch, payload_batch = _try_batch_generate_shots(
        session, agent_session, agent_session.id, "生成全部分镜图"
    )
    assert payload_batch and payload_batch.get("inflight") is True
    assert payload_batch.get("job_ids") == [job.id]
    assert "正在生成中" in reply_batch
    assert session.query(AgentConfirmation).count() == 0

    # 终态任务不再视为在途
    job.status = "done"
    session.commit()
    assert _inflight_shot_job(session, shot.id, "generate_keyframe") is None
