"""FX4：审批执行统一状态门禁 + 防重复执行。

改造前 execute_approval 在流程工具（合成/导出）与返工工具（重新生成）分支直接传
approved=True，不检查 confirmation.status；待审或已拒绝的申请都能直接执行，
而且执行成功后不记录「已执行」——非幂等工具（compose_video / export）在 Job 结束后
再调一次会重新合成。

本文件固定新的契约：
- 只有 approved 能执行，pending / rejected / cancelled 一律 409 approval_required；
- 原子认领（executed_at）保证同一审批最多一次实际执行；
- 重复执行直接回放上次结果（replayed: true），不再调用工具；
- 执行失败释放认领，允许人工重试。
"""
from __future__ import annotations

from datetime import datetime

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select
from sqlalchemy.orm import sessionmaker

from app.models import Base, Project, ids
from app.models.agent import AgentConfirmation, AgentSession, AgentTask
from app.models.ids import agent_task_id
from app.models.production import Job


@pytest.fixture()
def client(tmp_path, monkeypatch):
    import app.core.database as db_mod
    from app.core.config import clear_settings_cache
    from app.main import app

    monkeypatch.setenv('DLAB_MEDIA_DIR', str(tmp_path / 'media'))
    monkeypatch.setenv('DLAB_WORKER_EMBEDDED', 'false')
    clear_settings_cache()
    engine = db_mod.make_engine('sqlite:///' + str(tmp_path / 'fx4.db'))
    Base.metadata.create_all(engine)
    monkeypatch.setattr(db_mod, 'engine', engine)
    monkeypatch.setattr(
        db_mod,
        'SessionLocal',
        sessionmaker(bind=engine, autoflush=False, expire_on_commit=False),
    )
    yield TestClient(app)
    clear_settings_cache()


@pytest.fixture()
def db(client):
    import app.core.database as db_mod

    session = db_mod.SessionLocal()
    yield session
    session.close()


def _make_project(db) -> Project:
    now = datetime.now()
    project = Project(
        id=ids.project_id(),
        name='FX4 项目',
        aspect_ratio='9:16',
        creation_type='script',
        status='active',
        created_at=now,
        updated_at=now,
    )
    db.add(project)
    db.commit()
    return project


def _make_session(db, project_id: str) -> AgentSession:
    s = AgentSession(
        id=ids.agent_session_id(), title='FX4', status='active', project_id=project_id
    )
    db.add(s)
    db.commit()
    return s


def _make_confirmation(db, session: AgentSession, *, tool_name: str, status: str, args: dict):
    task = AgentTask(
        id=agent_task_id(),
        session_id=session.id,
        intent='pipeline_action',
        intent_goal=f'{tool_name} 审批',
        risk_level='high',
        confidence=1.0,
        status='running' if status == 'approved' else 'waiting_approval',
    )
    db.add(task)
    db.commit()
    conf = AgentConfirmation(
        id=ids.agent_confirmation_id() if hasattr(ids, 'agent_confirmation_id') else 'acf_fx4_' + task.id,
        task_id=task.id,
        tool_name=tool_name,
        args=args,
        status=status,
        kind='tool_approval',
    )
    db.add(conf)
    db.commit()
    return conf


def _fake_pipeline(db_factory, *, fail_first: list[bool]):
    """假流程工具：真实建 Job（供 Execution Verifier 校验），并记录调用次数。"""
    from app.services.agent_tool_impls import ToolResult

    calls = {'n': 0}

    def _execute(db_, tool_name, *, approved=False, **kwargs):
        assert approved is True
        calls['n'] += 1
        if fail_first and len(fail_first) >= calls['n'] and fail_first[calls['n'] - 1]:
            return ToolResult(ok=False, error_code='compose_failed', error_message='合成失败')
        job = Job(
            id=ids.job_id(),
            project_id=kwargs['project_id'],
            job_type='compose',
            status='queued',
            created_at=datetime.now(),
        )
        db_.add(job)
        db_.flush()
        return ToolResult(ok=True, data={'job_id': job.id, 'reused': False})

    return _execute, calls


def _fake_regen(db_factory, *, fail_first: list[bool]):
    from app.services.agent_tool_impls import ToolResult

    calls = {'n': 0}

    def _execute(db_, tool_name, *, approved=False, **kwargs):
        assert approved is True
        calls['n'] += 1
        if fail_first and len(fail_first) >= calls['n'] and fail_first[calls['n'] - 1]:
            return ToolResult(ok=False, error_code='regen_failed', error_message='重生成失败')
        job = Job(
            id=ids.job_id(),
            project_id=kwargs['project_id'],
            job_type='generate',
            status='queued',
            created_at=datetime.now(),
        )
        db_.add(job)
        db_.flush()
        return ToolResult(ok=True, data={'job_id': job.id})

    return _execute, calls


@pytest.mark.parametrize('status', ['pending', 'rejected', 'cancelled'])
def test_非approved状态一律拒绝执行(client, db, status, monkeypatch):
    project = _make_project(db)
    session = _make_session(db, project.id)
    conf = _make_confirmation(
        db, session, tool_name='compose_video', status=status, args={'project_id': project.id}
    )
    import app.services.pipeline_tools as pipeline_tools

    calls = {'n': 0}

    def _execute(db_, tool_name, *, approved=False, **kwargs):
        calls['n'] += 1
        raise AssertionError('不该被执行')

    monkeypatch.setattr(pipeline_tools, 'execute_pipeline_tool', _execute)

    res = client.post(f'/api/agent/sessions/{session.id}/approvals/{conf.id}/execute')
    assert res.status_code == 409, res.text
    assert res.json()['detail']['code'] == 'approval_required'
    assert calls['n'] == 0
    assert int(db.scalar(select(func.count()).select_from(Job)) or 0) == 0


def test_approved执行一次后重复请求回放结果(client, db, monkeypatch):
    project = _make_project(db)
    session = _make_session(db, project.id)
    conf = _make_confirmation(
        db, session, tool_name='compose_video', status='approved', args={'project_id': project.id}
    )
    import app.services.pipeline_tools as pipeline_tools

    execute, calls = _fake_pipeline(None, fail_first=[])
    monkeypatch.setattr(pipeline_tools, 'execute_pipeline_tool', execute)

    first = client.post(f'/api/agent/sessions/{session.id}/approvals/{conf.id}/execute')
    assert first.status_code == 200, first.text
    assert first.json()['replayed'] is False
    job_id = first.json()['job_id']

    second = client.post(f'/api/agent/sessions/{session.id}/approvals/{conf.id}/execute')
    assert second.status_code == 200, second.text
    assert second.json()['replayed'] is True
    assert second.json()['job_id'] == job_id

    assert calls['n'] == 1, '同一审批只允许一次实际执行'
    assert int(db.scalar(select(func.count()).select_from(Job)) or 0) == 1
    db.expire_all()
    row = db.get(AgentConfirmation, conf.id)
    assert row.executed_at is not None
    assert (row.execution_ref or {}).get('job_id') == job_id


def test_执行失败释放认领允许重试(client, db, monkeypatch):
    project = _make_project(db)
    session = _make_session(db, project.id)
    conf = _make_confirmation(
        db, session, tool_name='compose_video', status='approved', args={'project_id': project.id}
    )
    import app.services.pipeline_tools as pipeline_tools

    execute, calls = _fake_pipeline(None, fail_first=[True])
    monkeypatch.setattr(pipeline_tools, 'execute_pipeline_tool', execute)

    failed = client.post(f'/api/agent/sessions/{session.id}/approvals/{conf.id}/execute')
    assert failed.status_code == 400, failed.text
    db.expire_all()
    assert db.get(AgentConfirmation, conf.id).executed_at is None, '失败后必须放开认领'

    retry = client.post(f'/api/agent/sessions/{session.id}/approvals/{conf.id}/execute')
    assert retry.status_code == 200, retry.text
    assert retry.json()['replayed'] is False
    assert calls['n'] == 2
    db.expire_all()
    assert db.get(AgentConfirmation, conf.id).executed_at is not None


def test_返工工具同样受状态门禁保护(client, db, monkeypatch):
    project = _make_project(db)
    session = _make_session(db, project.id)
    args = {'project_id': project.id, 'target': 'keyframe'}
    pending = _make_confirmation(
        db, session, tool_name='regenerate_asset', status='pending', args=args
    )
    approved = _make_confirmation(
        db, session, tool_name='regenerate_asset', status='approved', args=args
    )
    import app.services.regen_tools as regen_tools

    execute, calls = _fake_regen(None, fail_first=[])
    monkeypatch.setattr(regen_tools, 'execute_regen_tool', execute)

    blocked = client.post(f'/api/agent/sessions/{session.id}/approvals/{pending.id}/execute')
    assert blocked.status_code == 409
    assert blocked.json()['detail']['code'] == 'approval_required'
    assert calls['n'] == 0

    ok = client.post(f'/api/agent/sessions/{session.id}/approvals/{approved.id}/execute')
    assert ok.status_code == 200, ok.text
    again = client.post(f'/api/agent/sessions/{session.id}/approvals/{approved.id}/execute')
    assert again.status_code == 200
    assert again.json()['replayed'] is True
    assert calls['n'] == 1


def test_执行中并发请求返回409(client, db, monkeypatch):
    """认领已置、结果未写回（另一请求正在执行）→ 409 approval_executing。"""
    project = _make_project(db)
    session = _make_session(db, project.id)
    conf = _make_confirmation(
        db, session, tool_name='compose_video', status='approved', args={'project_id': project.id}
    )
    # 模拟「另一请求已认领但还没写回结果」
    conf.executed_at = datetime.now()
    db.commit()

    res = client.post(f'/api/agent/sessions/{session.id}/approvals/{conf.id}/execute')
    assert res.status_code == 409, res.text
    assert res.json()['detail']['code'] == 'approval_executing'
