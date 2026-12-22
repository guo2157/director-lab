"""FX6：后台写歌词线程的取消竞态与孤儿任务。

问题：`_run_lyrics_job` 只在开始时读一次任务，随后调 LLM（耗时较长）。用户在这段时间
回复「取消」后，线程照常建歌词确认卡、发消息，手里的 task.status 还是 running，
`complete_task` 的状态机检查能通过 —— 已取消的任务会被改成 completed；卡片还会继续
接走用户后面的「可以 / 不行」。这类任务阶段既不挂 Job 也没有 ref，
reconcile_orphan_tasks 会跳过，进程重启后永远停在 running。

本文件固定：
- 取消后不再出卡、不再发歌词消息、任务保持 cancelled；
- 启动自检把中断的写歌词任务置 failed，之后能正常起新任务；
- 长时间无进展的写歌词任务被判定过期并释放。
"""
from __future__ import annotations

import threading
import time
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

LYRICS = '[Verse]\n夏夜的海风轻轻吹\n[Chorus]\n我们一起唱歌谣'


def _utc_ago(**kwargs) -> datetime:
    """数据库时间戳是 UTC（func.now()），测试构造过去时间也必须用 UTC。"""
    return datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(**kwargs)


@pytest.fixture()
def client(tmp_path, monkeypatch):
    from sqlalchemy.orm import sessionmaker

    import app.core.database as db_mod
    from app.core.config import clear_settings_cache
    from app.main import app
    from app.models import Base

    engine = db_mod.make_engine(f'sqlite:///{tmp_path / "lyrics_cancel.db"}')
    Base.metadata.create_all(engine)
    monkeypatch.setattr(db_mod, 'engine', engine)
    monkeypatch.setattr(
        db_mod,
        'SessionLocal',
        sessionmaker(bind=engine, autoflush=False, expire_on_commit=False),
    )
    clear_settings_cache()
    # RS6：本文件断言 v1 后台线程写歌词语义（threading.Event/取消回调/Task 状态），显式钉 v1。
    monkeypatch.setenv('DLAB_AGENT_CHAT_PIPELINE_V2', 'false')
    yield TestClient(app)
    clear_settings_cache()


@pytest.fixture()
def db(client):
    import app.core.database as db_mod

    session = db_mod.SessionLocal()
    yield session
    session.close()


@pytest.fixture()
def stub_music(monkeypatch):
    import app.music.service as music_service

    monkeypatch.setattr(music_service, 'check_sensitive', lambda *a, **k: None)
    monkeypatch.setattr(
        music_service, 'insert_lyrics_tags', lambda lyrics='', *a, **k: lyrics
    )
    return music_service


def _session(client):
    resp = client.post('/api/agent/sessions', json={'title': 'FX6'})
    assert resp.status_code == 201, resp.text
    return resp.json()['id']


def _lyrics_tasks(db, session_id):
    from app.models import Task

    db.expire_all()
    return (
        db.query(Task)
        .filter(Task.session_id == session_id, Task.task_type == 'music_lyrics')
        .order_by(Task.created_at.asc())
        .all()
    )


def _pending_lyrics_cards(db, session_id):
    from app.models import AgentConfirmation
    from app.services import review_confirmation as rc

    db.expire_all()
    return (
        db.query(AgentConfirmation)
        .filter(
            AgentConfirmation.session_id == session_id,
            AgentConfirmation.target_type == 'music_lyrics',
            AgentConfirmation.status == rc.STATUS_PENDING,
        )
        .all()
    )


def _wait(predicate, timeout=8.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.1)
    return False


def test_取消后线程不再出卡不改任务(client, db, stub_music, monkeypatch):
    import app.services.chat.music_handler as mh

    started = threading.Event()
    release = threading.Event()

    def _slow_lyrics(*args, **kwargs):
        started.set()
        release.wait(10)
        return LYRICS

    monkeypatch.setattr(mh, 'write_lyrics', _slow_lyrics)
    session_id = _session(client)

    first = client.post(
        f'/api/agent/sessions/{session_id}/chat', json={'content': '写一首关于夏天的歌'}
    )
    assert first.status_code == 200, first.text
    payload = first.json()['assistant_message']['payload'] or {}
    assert payload.get('route_action') == 'music_lyrics_writing'
    assert started.wait(10), '后台线程未进入写歌词'

    cancel = client.post(f'/api/agent/sessions/{session_id}/chat', json={'content': '取消'})
    assert cancel.status_code == 200, cancel.text
    assert (cancel.json()['assistant_message']['payload'] or {}).get('route_action') == (
        'music_lyrics_cancelled'
    )

    release.set()
    # 等线程真正跑完（没有 running 任务即视为收尾）
    _wait(lambda: all(t.status != 'running' for t in _lyrics_tasks(db, session_id)), 10)

    tasks = _lyrics_tasks(db, session_id)
    assert tasks and tasks[0].status == 'cancelled', [t.status for t in tasks]
    assert not _pending_lyrics_cards(db, session_id), '取消后不该再挂歌词确认卡'

    from app.models import AgentMessage

    db.expire_all()
    lyrics_msgs = [
        m
        for m in db.query(AgentMessage).filter(AgentMessage.session_id == session_id).all()
        if m.role == 'assistant' and '歌词写好了' in (m.content or '')
    ]
    assert not lyrics_msgs, '取消后不该再发歌词确认消息'


def test_启动自检回收中断任务后可重新发起(client, db, stub_music, monkeypatch):
    import app.services.chat.music_handler as mh
    from app.models import Task
    from app.services.task_orchestrator import fail_interrupted_lyrics_tasks

    session_id = _session(client)
    orphan = Task(
        id='tsk_lyrics_orphan',
        session_id=session_id,
        task_type='music_lyrics',
        title='写歌词：中断',
        status='running',
        progress=20,
        current_step='writing_lyrics',
        created_at=_utc_ago(hours=1),
        updated_at=_utc_ago(hours=1),
    )
    db.add(orphan)
    db.commit()

    assert fail_interrupted_lyrics_tasks(db) == 1
    db.expire_all()
    assert db.get(Task, orphan.id).status == 'failed'
    assert db.get(Task, orphan.id).error_code == 'lyrics_interrupted'

    monkeypatch.setattr(mh, 'write_lyrics', lambda *a, **k: LYRICS)
    resp = client.post(
        f'/api/agent/sessions/{session_id}/chat', json={'content': '写一首关于夏天的歌'}
    )
    assert resp.status_code == 200, resp.text
    payload = resp.json()['assistant_message']['payload'] or {}
    assert payload.get('route_action') == 'music_lyrics_writing'
    tasks = _lyrics_tasks(db, session_id)
    assert len(tasks) == 2, '旧的中断任务不该再挡住新任务'


def test_长时间无进展的写歌词任务被判过期(client, db, stub_music, monkeypatch):
    import app.services.chat.music_handler as mh
    from app.models import Task

    session_id = _session(client)
    stale = Task(
        id='tsk_lyrics_stale',
        session_id=session_id,
        task_type='music_lyrics',
        title='写歌词：卡住',
        status='running',
        progress=20,
        current_step='writing_lyrics',
        created_at=_utc_ago(hours=2),
        updated_at=_utc_ago(hours=2),
    )
    db.add(stale)
    db.commit()

    monkeypatch.setattr(mh, 'write_lyrics', lambda *a, **k: LYRICS)
    resp = client.post(
        f'/api/agent/sessions/{session_id}/chat', json={'content': '写一首关于夏天的歌'}
    )
    assert resp.status_code == 200, resp.text
    payload = resp.json()['assistant_message']['payload'] or {}
    assert payload.get('route_action') == 'music_lyrics_writing', '过期任务应释放，允许起新任务'

    db.expire_all()
    assert db.get(Task, stale.id).status == 'failed'
    assert db.get(Task, stale.id).error_code == 'lyrics_timeout'
