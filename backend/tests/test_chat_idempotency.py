"""FX3：/chat 请求幂等（client_msg_id）。

问题：一次 /chat 串起意图识别、摘要压缩、主回复三次 LLM 调用（最长数分钟），
前端 180 秒超时后判定失败、把原文放回输入框；用户再点发送时服务端仍在跑，
同一个生成/审批申请就被执行了两次。

本文件固定后端幂等契约：
- 同一 client_msg_id 二次提交 → 直接返回原消息对，不再执行任何逻辑；
- 原请求仍在处理（回复未落库）→ 409 chat_in_progress，并带回原 user 消息；
- 不带 client_msg_id 的旧请求行为不变。
"""
from __future__ import annotations

import threading

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select
from sqlalchemy.orm import sessionmaker

from app.models import Base, Project, ids
from app.models.agent import AgentConfirmation, AgentMessage, AgentSession, AgentTask
from app.models.production import Job
from app.models.task import Task as UnifiedTask


@pytest.fixture()
def client(tmp_path, monkeypatch):
    import app.core.database as db_mod
    from app.core.config import clear_settings_cache
    from app.main import app

    monkeypatch.setenv('DLAB_MEDIA_DIR', str(tmp_path / 'media'))
    monkeypatch.setenv('DLAB_WORKER_EMBEDDED', 'false')
    clear_settings_cache()
    engine = db_mod.make_engine('sqlite:///' + str(tmp_path / 'fx3.db'))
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
    from datetime import datetime

    now = datetime.now()
    project = Project(
        id=ids.project_id(),
        name='FX3 幂等测试项目',
        aspect_ratio='9:16',
        creation_type='script',
        status='active',
        created_at=now,
        updated_at=now,
    )
    db.add(project)
    db.commit()
    return project


def _new_session(db, *, project_id: str | None = None) -> AgentSession:
    s = AgentSession(
        id=ids.agent_session_id(), title='FX3 测试', status='active', project_id=project_id
    )
    db.add(s)
    db.commit()
    return s


def _stub_intent(monkeypatch, intent: str = 'generate_request'):
    import app.services.intent_router as ir_mod
    from app.services.intent_router import IntentResult

    def _classify(text, **kwargs):
        return IntentResult(intent, '帮我处理一下这个项目', risk_level='low', confidence=1.0,
                            source='test_stub')

    monkeypatch.setattr(ir_mod, 'classify_intent', _classify)


def _counts(db) -> dict[str, int]:
    def _n(model):
        return int(db.scalar(select(func.count()).select_from(model)) or 0)

    return {
        'tasks': _n(AgentTask),
        'unified': _n(UnifiedTask),
        'jobs': _n(Job),
        'confirmations': _n(AgentConfirmation),
        'messages': _n(AgentMessage),
    }


def test_同一client_msg_id二次提交不再执行(client, db, monkeypatch):
    project = _make_project(db)
    s = _new_session(db, project_id=project.id)
    _stub_intent(monkeypatch, 'generate_request')
    import app.api.v1.agent as agent_mod

    calls = {'n': 0}

    def _chat(self, messages, **kwargs):
        calls['n'] += 1
        return '幂等测试回复'

    monkeypatch.setattr(agent_mod.LLMClient, 'chat_messages', _chat)

    body = {'content': '帮我处理一下这个项目', 'client_msg_id': 'cm-fx3-1'}
    first = client.post(f'/api/agent/sessions/{s.id}/chat', json=body)
    assert first.status_code == 200, first.text
    first_body = first.json()
    assert first_body['user_message']['client_msg_id'] == 'cm-fx3-1'
    assert calls['n'] == 1
    before = _counts(db)

    second = client.post(f'/api/agent/sessions/{s.id}/chat', json=body)
    assert second.status_code == 200, second.text
    second_body = second.json()
    assert second_body.get('idempotent_replay') is True
    assert second_body['user_message']['id'] == first_body['user_message']['id']
    assert second_body['assistant_message']['id'] == first_body['assistant_message']['id']
    # 不再执行：LLM 没有被再调一次，任务/审批/Job/消息条数都没变
    assert calls['n'] == 1
    assert _counts(db) == before


def test_原请求处理中返回409并带原user消息(client, db, monkeypatch):
    project = _make_project(db)
    s = _new_session(db, project_id=project.id)
    _stub_intent(monkeypatch, 'generate_request')
    import app.api.v1.agent as agent_mod

    started = threading.Event()
    release = threading.Event()

    def _chat(self, messages, **kwargs):
        started.set()
        release.wait(10)
        return '处理完的回复'

    monkeypatch.setattr(agent_mod.LLMClient, 'chat_messages', _chat)

    body = {'content': '帮我处理一下这个项目', 'client_msg_id': 'cm-fx3-2'}
    holder: dict = {}

    def _first():
        holder['res'] = client.post(f'/api/agent/sessions/{s.id}/chat', json=body)

    t = threading.Thread(target=_first, daemon=True)
    t.start()
    assert started.wait(10), '首个请求未进入 LLM 调用'

    second = client.post(f'/api/agent/sessions/{s.id}/chat', json=body)
    assert second.status_code == 409, second.text
    detail = second.json()['detail']
    assert detail['code'] == 'chat_in_progress'
    assert detail['user_message']['content'] == '帮我处理一下这个项目'

    release.set()
    t.join(20)
    assert holder['res'].status_code == 200, holder['res'].text


def test_不带client_msg_id行为不变(client, db, monkeypatch):
    project = _make_project(db)
    s = _new_session(db, project_id=project.id)
    _stub_intent(monkeypatch, 'generate_request')
    import app.api.v1.agent as agent_mod

    calls = {'n': 0}

    def _chat(self, messages, **kwargs):
        calls['n'] += 1
        return f'第 {calls["n"]} 次回复'

    monkeypatch.setattr(agent_mod.LLMClient, 'chat_messages', _chat)

    body = {'content': '帮我处理一下这个项目'}
    first = client.post(f'/api/agent/sessions/{s.id}/chat', json=body)
    second = client.post(f'/api/agent/sessions/{s.id}/chat', json=body)
    assert first.status_code == 200, first.text
    assert second.status_code == 200, second.text
    # 没有幂等键就是两次独立请求：各自执行、各自落消息
    assert calls['n'] == 2
    assert second.json()['user_message']['id'] != first.json()['user_message']['id']
    assert 'idempotent_replay' not in second.json()
