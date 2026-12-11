"""FX1：会话消息分页回归（取最新 / 角色白名单 / 向上翻页）。

改造前 ``GET /agent/sessions/{id}/messages`` 按 seq asc 从第 1 页返回，前端固定
page_size=200；关联项目的会话每轮写 5-7 条 tool_event / approval 审计行，
三四十轮后就超过 200 条，切会话与补拉都只能看到最早的消息，最新一轮消失。
本文件固定新的三个可选参数，并锁定「不传新参数时行为逐字段不变」。
"""
from __future__ import annotations

from datetime import datetime, timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import sessionmaker

from app.models import Base
from app.models.agent import AgentMessage, AgentSession
from app.models.ids import agent_message_id

TOTAL = 260


@pytest.fixture()
def client(tmp_path, monkeypatch):
    import app.core.database as db_mod
    from app.core.config import clear_settings_cache
    from app.main import app

    monkeypatch.setenv('DLAB_MEDIA_DIR', str(tmp_path / 'media'))
    clear_settings_cache()
    engine = db_mod.make_engine('sqlite:///' + str(tmp_path / 'paging.db'))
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


@pytest.fixture()
def big_session(db):
    """写入 260 条混合消息（user / assistant / tool_event / approval）。"""
    now = datetime.now() - timedelta(hours=2)
    s = AgentSession(id='ags_fx1_paging', title='分页测试', status='active')
    s.created_at = now
    s.updated_at = now
    db.add(s)
    roles = ['user', 'assistant', 'tool_event', 'approval']
    for i in range(1, TOTAL + 1):
        db.add(
            AgentMessage(
                id=agent_message_id(),
                session_id=s.id,
                role=roles[(i - 1) % 4],
                content=f'消息 {i}',
                payload=None,
                seq=i,
                created_at=now + timedelta(seconds=i),
            )
        )
    db.commit()
    return s


def _get(client, sid, **params):
    res = client.get(f'/api/agent/sessions/{sid}/messages', params=params)
    assert res.status_code == 200, res.text
    return res.json()


def test_取最新一页返回最后200条且按seq升序(client, big_session):
    data = _get(client, big_session.id, latest='true', page_size=200)
    items = data['items']
    assert len(items) == 200
    seqs = [m['seq'] for m in items]
    assert seqs == sorted(seqs)
    assert seqs[-1] == TOTAL
    assert seqs[0] == TOTAL - 200 + 1
    assert data['total'] == TOTAL


def test_角色白名单过滤审计行(client, big_session):
    data = _get(client, big_session.id, latest='true', page_size=200, roles='user,assistant')
    roles = {m['role'] for m in data['items']}
    assert roles <= {'user', 'assistant'}
    # total 按过滤后计数：user / assistant 各占一半
    assert data['total'] == TOTAL // 2
    assert len(data['items']) == TOTAL // 2


def test_向上翻页before_seq取更早一页(client, big_session):
    first = _get(client, big_session.id, latest='true', page_size=50, roles='user,assistant')
    oldest_seq = first['items'][0]['seq']
    older = _get(
        client,
        big_session.id,
        latest='true',
        page_size=50,
        roles='user,assistant',
        before_seq=oldest_seq,
    )
    seqs = [m['seq'] for m in older['items']]
    assert seqs
    assert max(seqs) < oldest_seq
    assert seqs == sorted(seqs)
    assert len(seqs) == 50


def test_不传新参数与改造前一致(client, big_session):
    """兼容性锁定：默认仍是 seq asc 的第一页（after_seq / page / page_size 语义不变）。"""
    data = _get(client, big_session.id, page_size=20)
    assert [m['seq'] for m in data['items']] == list(range(1, 21))
    assert data['total'] == TOTAL
    assert data['page'] == 1
    assert data['page_size'] == 20

    page2 = _get(client, big_session.id, page=2, page_size=20)
    assert [m['seq'] for m in page2['items']] == list(range(21, 41))

    after = _get(client, big_session.id, after_seq=250)
    assert [m['seq'] for m in after['items']] == list(range(251, 261))
    assert after['total'] == 10


def test_最新一页叠加角色白名单与before_seq(client, big_session):
    data = _get(
        client,
        big_session.id,
        latest='true',
        page_size=10,
        roles='tool_event',
        before_seq=100,
    )
    seqs = [m['seq'] for m in data['items']]
    assert seqs == sorted(seqs)
    assert max(seqs) < 100
    assert {m['role'] for m in data['items']} == {'tool_event'}
    assert data['total'] == 25  # 1..99 中 seq % 4 == 3 的 tool_event（3,7,…,99）
