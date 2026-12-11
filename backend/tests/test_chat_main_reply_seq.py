"""FX2：主对话消息写入时取号，提交冲突可重放。

改造前 chat() 在调用 LLM 之前就手工算好 tool_event / assistant 的 seq（最长几分钟），
期间 worker 往同一会话写消息就会撞 (session_id, seq) 唯一索引 → 500，回复丢失、
任务停在进行中。本文件固定新的行为：
- 写入时才取号：LLM 返回前插入的消息占据中间序号，助手消息仍能顺延写入；
- 关联项目的会话（会产生 tool_event）同样不撞号；
- 连续 3 次冲突返回 503 seq_conflict，且任务落 failed（不悬挂在 running）。
"""
from __future__ import annotations

from datetime import datetime

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select
from sqlalchemy.orm import sessionmaker

from app.models import Base, Project, ids
from app.models.agent import AgentMessage, AgentSession, AgentTask
from app.models.ids import agent_message_id
from app.models.task import Task as UnifiedTask


@pytest.fixture()
def client(tmp_path, monkeypatch):
    import app.core.database as db_mod
    from app.core.config import clear_settings_cache
    from app.main import app

    monkeypatch.setenv('DLAB_MEDIA_DIR', str(tmp_path / 'media'))
    monkeypatch.setenv('DLAB_WORKER_EMBEDDED', 'false')
    clear_settings_cache()
    engine = db_mod.make_engine('sqlite:///' + str(tmp_path / 'fx2.db'))
    Base.metadata.create_all(engine)
    from sqlalchemy.orm import sessionmaker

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


def _make_project(db, name: str = 'FX2 测试项目') -> Project:
    now = datetime.now()
    project = Project(
        id=ids.project_id(),
        name=name,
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
        id=ids.agent_session_id(),
        title='FX2 测试',
        status='active',
        project_id=project_id,
    )
    db.add(s)
    db.commit()
    return s


def _stub_intent(monkeypatch, intent: str = 'generate_request', content_hint: str = ''):
    import app.services.intent_router as ir_mod
    from app.services.intent_router import IntentResult

    def _classify(text, **kwargs):
        return IntentResult(
            intent,
            content_hint or f'测试意图 {intent}',
            risk_level='low',
            confidence=1.0,
            source='test_stub',
        )

    monkeypatch.setattr(ir_mod, 'classify_intent', _classify)


def _stub_llm_with_worker_insert(monkeypatch, inserted: dict) -> None:
    """LLM 返回前用独立会话插入一条 assistant 消息（模拟 worker 写失败通知）。"""
    import app.api.v1.agent as agent_mod
    import app.core.database as db_mod

    def _chat(self, messages, **kwargs):
        other = db_mod.SessionLocal()
        try:
            max_seq = (
                other.scalar(
                    select(func.max(AgentMessage.seq)).where(
                        AgentMessage.session_id == inserted['session_id']
                    )
                )
                or 0
            )
            other.add(
                AgentMessage(
                    id=agent_message_id(),
                    session_id=inserted['session_id'],
                    role='assistant',
                    content='worker 并发写入的通知',
                    payload=None,
                    seq=max_seq + 1,
                    created_at=__import__('datetime').datetime.now(),
                )
            )
            other.commit()
            inserted['seq'] = max_seq + 1
        finally:
            other.close()
        return '这是主对话的回复内容'

    monkeypatch.setattr(agent_mod.LLMClient, 'chat_messages', _chat)


def test_worker并发写入后主回复顺延取号且任务闭环(client, db, monkeypatch):
    """主链路（关联项目 → 产生 tool_event → 进主对话 LLM）遇并发写仍能落库闭环。"""
    project = _make_project(db)
    s = _new_session(db, project_id=project.id)
    # generate_request 会建 AgentTask；文本里没有可定位的镜头/实体，
    # _try_create_generate_approval 返回 (None, None) → 回落主对话链路
    _stub_intent(monkeypatch, 'generate_request', '帮我处理一下这个项目')
    inserted = {'session_id': s.id, 'seq': 0}
    _stub_llm_with_worker_insert(monkeypatch, inserted)

    res = client.post(
        f'/api/agent/sessions/{s.id}/chat', json={'content': '帮我处理一下这个项目'}
    )
    assert res.status_code == 200, res.text
    body = res.json()
    assert body['assistant_message']['content'] == '这是主对话的回复内容'
    # worker 插入的那条在 LLM 期间占号，助手回复必须严格更大
    assert inserted['seq'] > body['user_message']['seq']
    assert body['assistant_message']['seq'] > inserted['seq']

    db.expire_all()
    task = db.scalars(select(AgentTask).where(AgentTask.session_id == s.id)).first()
    assert task is not None and task.status == 'completed'
    unified = db.scalars(select(UnifiedTask).where(UnifiedTask.session_id == s.id)).first()
    assert unified is not None and unified.status == 'completed'

    seqs = db.scalars(
        select(AgentMessage.seq).where(AgentMessage.session_id == s.id)
    ).all()
    assert len(seqs) == len(set(seqs))


def test_关联项目会话tool_event全部写入且序号不重复(client, db, monkeypatch):
    now = __import__('datetime').datetime.now()
    project = Project(
        id=ids.project_id(),
        name='FX2 测试项目',
        aspect_ratio='9:16',
        creation_type='script',
        status='active',
        created_at=now,
        updated_at=now,
    )
    db.add(project)
    db.commit()
    s = _new_session(db, project_id=project.id)
    _stub_intent(monkeypatch, 'query', '查看项目状态')
    inserted = {'session_id': s.id, 'seq': 0}
    _stub_llm_with_worker_insert(monkeypatch, inserted)

    res = client.post(
        f'/api/agent/sessions/{s.id}/chat', json={'content': '看看这个项目的进度'}
    )
    assert res.status_code == 200, res.text
    body = res.json()
    assert body['assistant_message']['seq'] > inserted['seq']

    rows = db.scalars(
        select(AgentMessage).where(
            AgentMessage.session_id == s.id, AgentMessage.role == 'tool_event'
        )
    ).all()
    assert rows, '关联项目会话必须写工具审计行'
    seqs = db.scalars(
        select(AgentMessage.seq).where(AgentMessage.session_id == s.id)
    ).all()
    assert len(seqs) == len(set(seqs))


def test_连续3次取号冲突返回503且任务不悬挂(client, db, monkeypatch):
    s = _new_session(db)
    _stub_intent(monkeypatch, 'generate_request', '帮我处理一下这件事')

    import app.api.v1.agent as agent_mod

    monkeypatch.setattr(
        agent_mod.LLMClient,
        'chat_messages',
        lambda self, messages, **kwargs: '永远不会落库的回复',
    )

    import app.services.chat.messages as messages_mod

    # 永远返回已被 user 消息占用的 seq 1 → 每次 flush 都撞唯一索引
    monkeypatch.setattr(messages_mod, 'next_message_seq', lambda db, sid: 1)

    res = client.post(
        f'/api/agent/sessions/{s.id}/chat', json={'content': '帮我处理一下这件事'}
    )
    assert res.status_code == 503, res.text
    assert res.json()['detail']['code'] == 'seq_conflict'

    # 本轮所有写入都在同一事务里被回滚，因此任务允许不存在；
    # 只要能读到，就必须是终态失败——绝不能停在 running / pending。
    db.expire_all()
    task = db.scalars(select(AgentTask).where(AgentTask.session_id == s.id)).first()
    assert task is None or task.status == 'failed'
    unified = db.scalars(select(UnifiedTask).where(UnifiedTask.session_id == s.id)).first()
    assert unified is None or unified.status == 'failed'


def test_冲突兜底把已存在的running任务置failed(db):
    """重放耗尽时，已落库的 running 任务必须在新事务里改成 failed（不悬挂）。"""
    import app.api.v1.agent as agent_mod

    session = _new_session(db)
    task = AgentTask(
        id=ids.agent_task_id(),
        session_id=session.id,
        intent='generate_request',
        intent_goal='悬挂任务',
        risk_level='low',
        confidence=1.0,
        status='running',
    )
    db.add(task)
    db.commit()
    unified = UnifiedTask(
        id=ids.task_id(),
        session_id=session.id,
        task_type='generate_request',
        title='悬挂任务',
        status='running',
        agent_task_id=task.id,
    )
    db.add(unified)
    db.commit()

    agent_mod._fail_tasks_after_seq_conflict(
        db,
        task_id=task.id,
        unified_task_id=unified.id,
        message='消息序号冲突，本轮回复未能落库，请重试',
    )

    db.expire_all()
    assert db.get(AgentTask, task.id).status == 'failed'
    assert db.get(UnifiedTask, unified.id).status == 'failed'
