"""MC4：音乐对话（计划 §7.1）。

覆盖范围：
- 用户直接给完整歌词 → 歌词确认卡；Agent 代写 → 后台写歌词任务；
- 敏感词拦截；
- 歌词卡通过 → 参数确认卡；参数卡通过 → 提交生成并挂统一任务阶段（MC3 桥接）；
- 历史记录已满 → 覆盖确认卡；
- 改写轮次达到上限（5 轮）；
- 写歌词成功 / 失败；
- 写歌词提示词已登记进提示词仓库。

LLM 与生成链路全部替换为确定性假实现，测试不依赖外部服务。
"""
from __future__ import annotations

from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient


@pytest.fixture()
def client(tmp_path, monkeypatch):
    from sqlalchemy.orm import sessionmaker

    import app.core.database as db_mod
    from app.core.config import clear_settings_cache
    from app.main import app

    engine = db_mod.make_engine(f'sqlite:///{tmp_path / "music_chat.db"}')
    from app.models import Base

    Base.metadata.create_all(engine)
    monkeypatch.setattr(db_mod, 'engine', engine)
    monkeypatch.setattr(
        db_mod,
        'SessionLocal',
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


def _make_session(client, db):
    from app.models import AgentSession

    resp = client.post('/api/agent/sessions', json={'title': '音乐会话'})
    assert resp.status_code == 201, resp.text
    session = db.get(AgentSession, resp.json()['id'])
    assert session is not None
    return session


LYRICS = '[Verse]\n夏夜的海风轻轻吹\n[Chorus]\n我们一起唱歌谣'
PARAMS = {
    'title': '夏夜海边',
    'lyrics': LYRICS,
    'style': 'folk',
    'mood': 'healing',
    'vocal_gender': 'female',
    'language': 'mandarin',
    'free_text': '海边夏夜的民谣',
    'duration_seconds': 60,
}


def _no_thread(monkeypatch):
    """把后台线程换成空实现，测试里手动同步执行写歌词逻辑。"""
    import app.services.chat.music_handler as mh

    class _T:
        def __init__(self, *args, **kwargs):
            self.args = args
            self.kwargs = kwargs

        def start(self):
            return None

    monkeypatch.setattr(mh, 'threading', SimpleNamespace(Thread=_T))
    return mh


def _pending(db, session_id: str, target_type: str):
    from app.models import AgentConfirmation
    from app.services import review_confirmation as rc

    db.expire_all()
    rows = db.query(AgentConfirmation).filter(
        AgentConfirmation.session_id == session_id,
        AgentConfirmation.target_type == target_type,
        AgentConfirmation.status == rc.STATUS_PENDING,
    ).all()
    return rows[-1] if rows else None


class TestSelfLyrics:
    def test_给歌词生成歌词确认卡(self, client, db):
        session = _make_session(client, db)
        resp = client.post(
            f'/api/agent/sessions/{session.id}/chat',
            json={'content': '写一首歌，歌词如下：\n' + LYRICS},
        )
        assert resp.status_code == 200, resp.text
        payload = resp.json()['assistant_message']['payload']
        assert payload['route_action'] == 'music_lyrics_review'
        assert payload['confirmation']['target_type'] == 'music_lyrics'
        assert payload['confirmation']['domain'] == 'music'
        assert _pending(db, session.id, 'music_lyrics') is not None

    def test_敏感词拦截(self, client, db, monkeypatch):
        import app.music.service as music_service

        monkeypatch.setattr(music_service, 'check_sensitive', lambda *a, **k: '测试词')
        session = _make_session(client, db)
        resp = client.post(
            f'/api/agent/sessions/{session.id}/chat',
            json={'content': '写一首歌，歌词如下：\n' + LYRICS},
        )
        assert resp.status_code == 200, resp.text
        payload = resp.json()['assistant_message']['payload']
        assert payload['route_action'] == 'music_sensitive_blocked'
        assert '敏感词' in resp.json()['assistant_message']['content']
        assert _pending(db, session.id, 'music_lyrics') is None


class TestLyricsApprove:
    def test_歌词通过进入参数确认(self, client, db):
        import app.services.chat.music_handler as mh

        session = _make_session(client, db)
        card = mh.create_music_confirmation(
            db,
            session.id,
            target_type=mh.TARGET_LYRICS,
            confirmation_type=mh.TYPE_LYRICS_REVIEW,
            question='确认歌词吗',
            args={'lyrics': LYRICS, 'topic': '夏夜海边', 'source_text': '写一首夏夜的歌'},
        )
        db.commit()
        resp = client.post(
            f'/api/agent/sessions/{session.id}/reviews/{card.id}/resolve',
            json={'action': 'approve'},
        )
        assert resp.status_code == 200, resp.text
        assert '确认按以下参数' in resp.json()['reply']
        params_card = _pending(db, session.id, 'music_params')
        assert params_card is not None
        assert params_card.args['params']['lyrics'] == LYRICS

    def test_改写达到轮次上限(self, client, db):
        from app.services.chat import music_handler as mh
        from app.services.chat.pending_resolver import pending_resolver

        session = _make_session(client, db)
        card = mh.create_music_confirmation(
            db,
            session.id,
            target_type=mh.TARGET_LYRICS,
            confirmation_type=mh.TYPE_LYRICS_REVIEW,
            question='确认歌词吗',
            args={'lyrics': LYRICS, 'topic': '夏夜海边', 'source_text': '写一首夏夜的歌'},
            version=mh.MAX_LYRIC_REVISIONS,
            round_no=mh.MAX_LYRIC_REVISIONS,
        )
        db.commit()
        result = pending_resolver.apply(
            db,
            session,
            card,
            action='reject',
            comment='副歌再燃一点',
            user_response='副歌再燃一点',
            matched_by='test',
        )
        db.commit()
        assert '上限' in result.reply
        assert result.payload['music_revision_limit'] is True


class TestSubmit:
    def test_参数通过提交并挂统一任务(self, client, db, monkeypatch):
        import app.music.service as music_service
        from app.services.chat import music_handler as mh
        from app.services.chat.pending_resolver import pending_resolver
        from app.models import Task, TaskStage

        created: dict = {}

        def _fake_create(db_, payload):
            created.update(payload)
            return SimpleNamespace(id='mt_test1')

        monkeypatch.setattr(music_service, 'create_task', _fake_create)
        session = _make_session(client, db)
        card = mh.create_music_confirmation(
            db,
            session.id,
            target_type=mh.TARGET_PARAMS,
            confirmation_type=mh.TYPE_PARAMS_REVIEW,
            question='确认参数吗',
            args={'params': dict(PARAMS)},
        )
        db.commit()
        result = pending_resolver.apply(
            db, session, card, action='approve', user_response='可以', matched_by='test'
        )
        db.commit()
        assert created['title'] == '夏夜海边'
        assert created['session_id'] == session.id
        task = db.query(Task).filter(Task.task_type == 'music').one()
        assert task.session_id == session.id
        stage = db.query(TaskStage).filter(TaskStage.ref_id == 'mt_test1').one()
        assert stage.ref_type == 'music_task'
        assert stage.task_id == task.id
        assert result.payload['music_task_id'] == 'mt_test1'

    def test_历史已满生成覆盖确认卡(self, client, db, monkeypatch):
        import app.music.service as music_service
        from app.services.chat import music_handler as mh
        from app.services.chat.pending_resolver import pending_resolver
        from app.services.errors import biz_error

        def _raise(db_, payload):
            raise biz_error(
                code='history_limit_reached',
                http=409,
                message='历史记录已达上限（2 条），需确认覆盖最旧记录后才能继续',
                history_limit=2,
                oldest_task_id='mt_old',
                oldest_lyrics='旧歌词片段',
            )

        monkeypatch.setattr(music_service, 'create_task', _raise)
        session = _make_session(client, db)
        card = mh.create_music_confirmation(
            db,
            session.id,
            target_type=mh.TARGET_PARAMS,
            confirmation_type=mh.TYPE_PARAMS_REVIEW,
            question='确认参数吗',
            args={'params': dict(PARAMS)},
        )
        db.commit()
        result = pending_resolver.apply(
            db, session, card, action='approve', user_response='可以', matched_by='test'
        )
        db.commit()
        assert '覆盖' in result.reply
        assert _pending(db, session.id, 'music_overwrite') is not None


class TestLyricsJob:
    def test_写歌词成功后生成确认卡(self, client, db, monkeypatch):
        mh = _no_thread(monkeypatch)
        monkeypatch.setattr(mh, 'write_lyrics', lambda *a, **k: LYRICS)
        import app.music.service as music_service

        monkeypatch.setattr(
            music_service,
            'insert_lyrics_tags',
            lambda payload: payload.get('lyrics') or '',
        )
        session = _make_session(client, db)
        task = mh.start_lyrics_job(db, session, topic='夏夜海边', brief={'style': 'folk'})
        db.commit()
        mh._run_lyrics_job(task.id, session.id, {'topic': '夏夜海边', 'style': 'folk'})
        card = _pending(db, session.id, 'music_lyrics')
        assert card is not None
        assert '夏夜的海风' in card.args['lyrics']
        refreshed = db.get(type(task), task.id)
        db.refresh(refreshed)
        assert refreshed.status == 'completed'

    def test_写歌词失败标记任务失败(self, client, db, monkeypatch):
        mh = _no_thread(monkeypatch)

        def _boom(*args, **kwargs):
            raise RuntimeError('LLM 不可用')

        monkeypatch.setattr(mh, 'write_lyrics', _boom)
        session = _make_session(client, db)
        task = mh.start_lyrics_job(db, session, topic='夏夜海边', brief={})
        db.commit()
        mh._run_lyrics_job(task.id, session.id, {'topic': '夏夜海边'})
        from app.models import AgentMessage

        db.expire_all()
        refreshed = db.get(type(task), task.id)
        db.refresh(refreshed)
        assert refreshed.status == 'failed'
        rows = db.query(AgentMessage).filter(AgentMessage.session_id == session.id).all()
        assert any('写歌词失败' in (r.content or '') for r in rows)
        assert _pending(db, session.id, 'music_lyrics') is None


class TestTextReply:
    """MC4：挂起音乐卡时，纯文本答复必须回到音乐领域裁决。

    回归点：早前待确认裁决只取短剧卡、领域判定也不看挂起卡，
    用户对音乐卡回一句『可以』会被判成短剧请求，进而落到需要模型的
    意图识别并报 llm_unconfigured，音乐卡永远无法用文字推进。
    """

    def test_纯文本可以裁决歌词卡并进入参数确认(self, client, db):
        import app.services.chat.music_handler as mh

        session = _make_session(client, db)
        card = mh.create_music_confirmation(
            db,
            session.id,
            target_type=mh.TARGET_LYRICS,
            confirmation_type=mh.TYPE_LYRICS_REVIEW,
            question='确认歌词吗',
            args={'lyrics': LYRICS, 'topic': '夏夜海边', 'source_text': '写一首夏夜的歌'},
        )
        db.commit()

        resp = client.post(
            f'/api/agent/sessions/{session.id}/chat',
            json={'content': '可以'},
        )
        assert resp.status_code == 200, resp.text
        payload = resp.json()['assistant_message']['payload']
        assert payload['route_action'] == 'confirmation_resolved'
        assert payload['domain'] == 'music'

        from app.models import AgentConfirmation

        db.expire_all()
        assert db.get(AgentConfirmation, card.id).status != 'pending'
        assert _pending(db, session.id, 'music_params') is not None

    def test_纯文本取消歌词卡回到空闲(self, client, db):
        import app.services.chat.music_handler as mh

        session = _make_session(client, db)
        card = mh.create_music_confirmation(
            db,
            session.id,
            target_type=mh.TARGET_LYRICS,
            confirmation_type=mh.TYPE_LYRICS_REVIEW,
            question='确认歌词吗',
            args={'lyrics': LYRICS, 'topic': '夏夜海边', 'source_text': '写一首夏夜的歌'},
        )
        db.commit()

        resp = client.post(
            f'/api/agent/sessions/{session.id}/chat',
            json={'content': '不用了，取消吧'},
        )
        assert resp.status_code == 200, resp.text
        payload = resp.json()['assistant_message']['payload']
        assert payload['route_action'] == 'confirmation_resolved'
        assert payload['domain'] == 'music'
        assert payload['music_stage'] == mh.STAGE_IDLE

        from app.models import AgentConfirmation

        db.expire_all()
        assert db.get(AgentConfirmation, card.id).status != 'pending'
        assert _pending(db, session.id, 'music_params') is None


class TestPrompt:
    def test_写歌词提示词已注册(self, client):
        from app.services.prompt_store import ensure_registered, get_prompt

        ensure_registered()
        assert '作词' in get_prompt('music_lyrics_writer')
