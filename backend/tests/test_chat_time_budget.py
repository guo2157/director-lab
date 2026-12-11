"""FX3：/chat 请求级时间预算（后端主动收尾，返回 504）。

前端超时原本是 180 秒，而 llm_timeout_seconds 是 600 秒且最多重试 3 次：
超时后前端判定失败、原文回填，用户再点发送就会重复执行同一申请。
现在后端先到预算（agent_chat_total_budget_seconds，默认 150 < 前端 150+30），
主动把任务置 failed 并返回 504 chat_budget_exceeded，且不再继续重试。
"""
from __future__ import annotations

import time
from datetime import datetime

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import sessionmaker

from app.models import Base, Project, ids
from app.models.agent import AgentSession, AgentTask
from app.models.task import Task as UnifiedTask

BUDGET = 4.0


@pytest.fixture()
def client(tmp_path, monkeypatch):
    import app.core.database as db_mod
    from app.core.config import clear_settings_cache
    from app.main import app

    monkeypatch.setenv('DLAB_MEDIA_DIR', str(tmp_path / 'media'))
    monkeypatch.setenv('DLAB_WORKER_EMBEDDED', 'false')
    monkeypatch.setenv('DLAB_AGENT_CHAT_TOTAL_BUDGET_SECONDS', str(BUDGET))
    clear_settings_cache()
    engine = db_mod.make_engine('sqlite:///' + str(tmp_path / 'fx3budget.db'))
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


def _setup(db):
    now = datetime.now()
    project = Project(
        id=ids.project_id(),
        name='FX3 预算测试项目',
        aspect_ratio='9:16',
        creation_type='script',
        status='active',
        created_at=now,
        updated_at=now,
    )
    db.add(project)
    db.commit()
    s = AgentSession(
        id=ids.agent_session_id(),
        title='FX3 预算',
        status='active',
        project_id=project.id,
    )
    db.add(s)
    db.commit()
    return s


def test_超预算返回504且不再重试(client, db, monkeypatch):
    s = _setup(db)

    import app.api.v1.agent as agent_mod
    import app.services.intent_router as ir_mod
    from app.services.intent_router import IntentResult
    from app.integrations.llm import LLMError

    monkeypatch.setattr(
        ir_mod,
        'classify_intent',
        lambda text, **kwargs: IntentResult(
            'generate_request', '帮我处理一下这个项目', risk_level='low', confidence=1.0,
            source='test_stub',
        ),
    )

    calls = {'n': 0}

    def _slow_chat(self, messages, **kwargs):
        calls['n'] += 1
        # 模拟一次慢调用：耗时超过整个请求预算，然后像真实客户端那样抛超时
        time.sleep(BUDGET + 0.2)
        raise LLMError('llm_timeout', '语言模型请求超时')

    monkeypatch.setattr(agent_mod.LLMClient, 'chat_messages', _slow_chat)

    started = time.monotonic()
    res = client.post(f'/api/agent/sessions/{s.id}/chat', json={'content': '帮我处理一下这个项目'})
    elapsed = time.monotonic() - started

    assert res.status_code == 504, res.text
    assert res.json()['detail']['code'] == 'chat_budget_exceeded'
    # 只跑了一次：剩余预算不足以退避+重试，不再继续
    assert calls['n'] == 1
    # 总耗时不应远大于预算（容差 2 秒，覆盖测试进程开销）
    assert elapsed < BUDGET + 2.0, elapsed

    db.expire_all()
    task = db.scalars(select(AgentTask).where(AgentTask.session_id == s.id)).first()
    assert task is not None and task.status == 'failed'
    assert task.result_summary is None or 'chat_budget_exceeded' in (task.result_summary or '')
    unified = db.scalars(select(UnifiedTask).where(UnifiedTask.session_id == s.id)).first()
    assert unified is not None and unified.status == 'failed'
    assert unified.error_code == 'chat_budget_exceeded'


def test_预算内正常返回(client, db, monkeypatch):
    s = _setup(db)

    import app.api.v1.agent as agent_mod
    import app.services.intent_router as ir_mod
    from app.services.intent_router import IntentResult

    monkeypatch.setattr(
        ir_mod,
        'classify_intent',
        lambda text, **kwargs: IntentResult(
            'generate_request', '帮我处理一下这个项目', risk_level='low', confidence=1.0,
            source='test_stub',
        ),
    )
    monkeypatch.setattr(
        agent_mod.LLMClient, 'chat_messages', lambda self, messages, **kwargs: '正常回复'
    )

    res = client.post(f'/api/agent/sessions/{s.id}/chat', json={'content': '帮我处理一下这个项目'})
    assert res.status_code == 200, res.text
    assert res.json()['assistant_message']['content'] == '正常回复'
