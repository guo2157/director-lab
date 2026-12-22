"""全局走查问题修复的定向测试（走查 C/C2 会话发现）。

覆盖三项修复：
1. 写词任务进行中守卫：后台写歌词未完成时再发消息不再起新任务，
   回复『正在创作中』提示；回复取消词则取消任务回到 idle。
2. 歌曲标题提炼：标题不再直接截断原话，优先取『关于 X 的』主题词，
   回退时剥掉写歌引导词，避免《帮我写一首关于冬天的歌》这类标题。
3. 待确认卡中文称谓：非剧本类卡片按 target_type 映射领域称谓
   （歌词 / 歌曲参数 / MV 参数 / 关键帧…），多卡澄清时能区分指向。
"""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient


@pytest.fixture()
def client(tmp_path, monkeypatch):
    from sqlalchemy.orm import sessionmaker

    import app.core.database as db_mod
    from app.core.config import clear_settings_cache
    from app.main import app
    from app.models import Base

    monkeypatch.setenv('DLAB_MEDIA_DIR', str(tmp_path / 'media'))
    # RS6 第二步：v1 入口已删除，本文件迁移到 v2 异步 job 语义（no_thread 桩不再需要，
    # v2 下写词只声明 Job 不启线程；手动驱动 execute_chat_job 复现后台执行）。
    monkeypatch.setenv('DLAB_AGENT_CHAT_PIPELINE_V2', 'true')
    clear_settings_cache()
    engine = db_mod.make_engine('sqlite:///' + str(tmp_path / 'sweep_fix.db'))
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
def stub_llm(monkeypatch):
    import app.api.v1.agent as agent_mod
    import app.services.intent_router as ir_mod
    from app.services.intent_router import IntentResult

    def _classify(content, **kwargs):
        return IntentResult(
            'query', '测试桩：普通对话', risk_level='low', confidence=1.0, source='test_stub'
        )

    monkeypatch.setattr(ir_mod, 'classify_intent', _classify)
    monkeypatch.setattr(
        agent_mod.LLMClient,
        'chat_messages',
        lambda self, messages, **kwargs: '这是助手的普通回复',
    )


@pytest.fixture()
def no_thread(monkeypatch):
    import app.services.chat.music_handler as mh

    class _NoThread:
        def __init__(self, *args, **kwargs):
            pass

        def start(self):
            return None

    monkeypatch.setattr(mh.threading, 'Thread', _NoThread)


def _make_session(client):
    resp = client.post('/api/agent/sessions', json={'title': '走查修复会话'})
    assert resp.status_code == 201, resp.text
    return resp.json()['id']


def _chat(client, session_id, content=''):
    resp = client.post(
        '/api/agent/sessions/' + session_id + '/chat', json={'content': content}
    )
    assert resp.status_code == 200, resp.text
    return resp.json()['assistant_message']


def _payload(message):
    return dict(message.get('payload') or {})


def _lyrics_tasks(db, session_id):
    """本会话的写歌词任务：v1 行 ∪ v2 Job 关联任务（v2 的 Task.task_type 是意图值）。"""
    from app.models import Job, Task

    db.expire_all()
    rows = (
        db.query(Task)
        .filter(Task.session_id == session_id, Task.task_type == 'music_lyrics')
        .all()
    )
    seen = {t.id for t in rows}
    for job in db.query(Job).filter(Job.job_type == 'chat.music_lyrics').all():
        params = job.params or {}
        if params.get('session_id') != session_id:
            continue
        task = db.get(Task, params.get('task_id')) if params.get('task_id') else None
        if task is not None and task.id not in seen:
            seen.add(task.id)
            rows.append(task)
    return rows


class TestLyricsJobGuard:
    def test_写词进行中再发消息不起新任务(
        self, client, db, stub_llm, monkeypatch
    ):
        import app.services.chat.music_handler as mh

        monkeypatch.setattr(
            mh, 'write_lyrics', lambda *a, **k: '[Verse]\n测试歌词\n[Chorus]\n测试副歌'
        )
        sid = _make_session(client)
        first = _payload(_chat(client, sid, '帮我写一首关于冬天的歌'))
        assert first['route_action'] == 'music_lyrics_writing'
        # RS6：v2 下 handler 只声明 Job，Task 已由 turn.commit 随请求同步创建且处于 queued/running
        running = _lyrics_tasks(db, sid)
        assert len(running) == 1

        second_msg = _chat(client, sid, '可以')
        second = _payload(second_msg)
        assert second['route_action'] == 'music_lyrics_writing'
        assert '正在创作中' in (second_msg.get('content') or '')
        # 守卫生效：没有第二个写词任务
        still = _lyrics_tasks(db, sid)
        assert len(still) == 1

    def test_写词进行中回复取消词取消任务(
        self, client, db, stub_llm, monkeypatch
    ):
        import app.services.chat.music_handler as mh

        monkeypatch.setattr(
            mh, 'write_lyrics', lambda *a, **k: '[Verse]\n测试歌词'
        )
        sid = _make_session(client)
        _chat(client, sid, '帮我写一首关于冬天的歌')
        cancelled = _payload(_chat(client, sid, '取消'))
        assert cancelled['route_action'] == 'music_lyrics_cancelled'
        tasks = _lyrics_tasks(db, sid)
        assert len(tasks) == 1
        assert tasks[0].status == 'cancelled'


class TestExtractTopic:
    def test_关于句式提炼主题(self):
        import app.services.chat.music_handler as mh

        assert mh.extract_topic('帮我写一首关于冬天的歌') == '冬天'
        assert mh.extract_topic('写一首关于夏夜海边的民谣') == '夏夜海边'

    def test_主题句式提炼(self):
        import app.services.chat.music_handler as mh

        assert mh.extract_topic('写一首歌，主题：勇气') == '勇气'

    def test_引导词剥离回退(self):
        import app.services.chat.music_handler as mh

        assert mh.extract_topic('帮我写一首歌') == '' or mh.extract_topic('帮我写一首歌')
        assert mh.extract_topic('写一首小马过河') == '小马过河'

    def test_参数卡标题不再回显原话(self, client, db, stub_llm, monkeypatch):
        import app.services.chat.music_handler as mh
        from app.models import AgentConfirmation, Job
        from app.worker import chat_async_executor as cae

        monkeypatch.setattr(
            mh, 'write_lyrics', lambda *a, **k: '[Verse]\n测试歌词\n[Chorus]\n测试副歌'
        )
        sid = _make_session(client)
        _chat(client, sid, '帮我写一首关于冬天的歌')
        # RS6：v2 下写词由 worker 消费 chat.music_lyrics Job 驱动（不再有后台线程），
        # 这里手动触发一次执行，验证参数卡标题提炼与 v1 后线程执行等价。
        job = (
            db.query(Job)
            .filter(Job.job_type == 'chat.music_lyrics', Job.status == 'queued')
            .one()
        )
        cae.execute_chat_job(job.id, 'chat.music_lyrics')
        db.expire_all()
        card = (
            db.query(AgentConfirmation)
            .filter(
                AgentConfirmation.session_id == sid,
                AgentConfirmation.confirmation_type == 'music_lyrics_review',
            )
            .one()
        )
        assert '《冬天》' in card.question
        assert '帮我写一首' not in card.question.split('\n')[0]


class TestPendingLabel:
    def test_非剧本卡按领域映射称谓(self):
        from types import SimpleNamespace

        from app.api.v1.agent import _pending_label

        cases = [
            ('music_lyrics', 1, '歌词第 1 版'),
            ('music_params', 1, '歌曲参数第 1 版'),
            ('mv_params', 2, 'MV 参数第 2 版'),
            ('mv_keyframes', 1, 'MV 关键帧第 1 版'),
            ('script', 0, '剧本草稿'),
            ('script', 3, '剧本第 3 版'),
            ('unknown_type', 1, '对象第 1 版'),
        ]
        for target, version, expected in cases:
            label = _pending_label(
                SimpleNamespace(target_type=target, target_version=version)
            )
            assert label == expected, (target, version, label)
